package com.portfoliarr.app.widget

import android.content.Context

/**
 * Per-widget configuration and cache (#51).
 *
 * The Android launcher can host several widget instances, each bound to its
 * own portfolio, so every value is keyed by appWidgetId. The token is a
 * scoped, revocable, read-only credential — not the session — and it must be
 * readable by a background worker with no prompt, so it lives in this
 * app-private preferences file (the OS sandbox is the at-rest protection;
 * encrypting it under the biometric keystore would make the widget unable to
 * refresh while the phone is locked). These preferences are excluded from
 * Android backup (the widget prefs file is named in the manifest's backup
 * exclusions), so a restored backup can never resurrect a token onto a
 * different device or a stale server origin.
 *
 * The cached payload is what lets a widget paint instantly on add/resize/
 * reboot, before the network answers; fetchedAt feeds the "as of" line and
 * attemptFailed tints it when the last refresh did not succeed.
 *
 * Concurrency: every mutation is guarded by [LOCK] and every conditional
 * write compares the generation/token/origin it was captured with, so a
 * worker that fetched with a token since replaced (user reconnected, server
 * repointed, token revoked elsewhere) can never overwrite newer state. The
 * generation advances on every config change and on token clear; a stale
 * fetch therefore fails its compare and writes nothing. Storage goes
 * through [KeyValueStore] with all values encoded as strings, which keeps
 * this class fully testable on a plain JVM with a fake store.
 */
class WidgetStore internal constructor(private val kv: KeyValueStore) {

    constructor(context: Context) : this(
        SharedPreferencesKeyValueStore(
            context.applicationContext.getSharedPreferences(
                PREFS_NAME, Context.MODE_PRIVATE))
    )

    /**
     * One widget's complete stored state, read in a single locked pass so a
     * renderer or worker never mixes a token from one config generation
     * with a payload from another. Defaults: tokenId -1, fetchedAt 0,
     * attemptFailed false, generation 0.
     */
    data class WidgetSnapshot(
        val token: String?,
        val tokenId: Int,
        val portfolioName: String?,
        val origin: String?,
        val payload: String?,
        val fetchedAt: Long,
        val attemptFailed: Boolean,
        val generation: Int,
    )

    fun snapshot(id: Int): WidgetSnapshot = synchronized(LOCK) {
        WidgetSnapshot(
            token = kv.getString(key("token", id)),
            tokenId = kv.getString(key("token_id", id))?.toIntOrNull() ?: -1,
            portfolioName = kv.getString(key("name", id)),
            origin = kv.getString(key("origin", id)),
            payload = kv.getString(key("payload", id)),
            fetchedAt = kv.getString(key("fetched_at", id))?.toLongOrNull() ?: 0L,
            attemptFailed = kv.getString(key("failed", id)) == "true",
            generation = kv.getString(key("gen", id))?.toIntOrNull() ?: 0,
        )
    }

    fun saveConfig(
        id: Int,
        token: String,
        tokenId: Int,
        portfolioName: String,
        origin: String,
    ) {
        synchronized(LOCK) {
            val generation = currentGeneration(id)
            kv.transact(
                puts = mapOf(
                    key("token", id) to token,
                    key("token_id", id) to tokenId.toString(),
                    key("name", id) to portfolioName,
                    key("origin", id) to origin,
                    key("gen", id) to (generation + 1).toString(),
                ),
                removes = setOf(
                    key("payload", id),
                    key("fetched_at", id),
                    key("failed", id),
                ),
            )
        }
    }

    /**
     * Save a fetched payload only when the widget still carries the exact
     * generation/token/origin the fetch started with. Returns whether the
     * write landed.
     */
    fun saveResultIfCurrent(
        id: Int,
        generation: Int,
        token: String,
        origin: String,
        payloadJson: String,
        fetchedAtMillis: Long,
    ): Boolean = synchronized(LOCK) {
        if (!isCurrent(id, generation, token, origin)) {
            false
        } else {
            kv.transact(
                puts = mapOf(
                    key("payload", id) to payloadJson,
                    key("fetched_at", id) to fetchedAtMillis.toString(),
                    key("failed", id) to "false",
                ),
                removes = emptySet(),
            )
            true
        }
    }

    /** Mark the last refresh failed, but only for the config that fetched. */
    fun markFailedIfCurrent(
        id: Int,
        generation: Int,
        token: String,
        origin: String,
    ): Boolean = synchronized(LOCK) {
        if (!isCurrent(id, generation, token, origin)) {
            false
        } else {
            kv.transact(
                puts = mapOf(key("failed", id) to "true"),
                removes = emptySet(),
            )
            true
        }
    }

    /**
     * Drop a revoked token (401) without deleting the widget's identity:
     * name/origin are kept so the widget can show its connect state and a
     * reconnect knows what server it targeted. The generation advances so
     * any other in-flight fetch for the dead token also fails its compare.
     */
    fun clearTokenIfCurrent(
        id: Int,
        generation: Int,
        token: String,
        origin: String,
    ): Boolean = synchronized(LOCK) {
        if (!isCurrent(id, generation, token, origin)) {
            false
        } else {
            val newGeneration = currentGeneration(id)
            kv.transact(
                puts = mapOf(key("gen", id) to (newGeneration + 1).toString()),
                removes = setOf(
                    key("token", id),
                    key("token_id", id),
                    key("payload", id),
                    key("fetched_at", id),
                    key("failed", id),
                ),
            )
            true
        }
    }

    /** Refresh the stored portfolio name from a fresh payload, if current. */
    fun updatePortfolioNameIfCurrent(
        id: Int,
        generation: Int,
        token: String,
        origin: String,
        name: String,
    ): Boolean = synchronized(LOCK) {
        if (!isCurrent(id, generation, token, origin)) {
            false
        } else {
            kv.transact(
                puts = mapOf(key("name", id) to name),
                removes = emptySet(),
            )
            true
        }
    }

    /**
     * Every widget id that has any stored key. The id is the suffix after
     * the last '_' and only counts when the prefix is a known widget key
     * name, so unrelated keys can never fabricate a widget.
     */
    fun storedWidgetIds(): Set<Int> = synchronized(LOCK) {
        val ids = HashSet<Int>()
        for (storedKey in kv.keys()) {
            val separator = storedKey.lastIndexOf('_')
            if (separator <= 0) continue
            if (storedKey.substring(0, separator) !in KEYS) continue
            val id = storedKey.substring(separator + 1).toIntOrNull() ?: continue
            ids.add(id)
        }
        ids
    }

    /** Delete state for widgets the launcher no longer hosts. */
    fun removeOrphans(activeIds: Set<Int>) {
        synchronized(LOCK) {
            for (id in storedWidgetIds() - activeIds) {
                remove(id)
            }
        }
    }

    /**
     * Move every key of [oldId] to [newId] with identical values (used when
     * the launcher restores a widget under a new id). A no-op when the ids
     * are equal. Values are copied raw, so a half-migrated widget can never
     * mix old and new encodings.
     */
    fun migrateWidgetId(oldId: Int, newId: Int) {
        synchronized(LOCK) {
            if (oldId == newId) return@synchronized
            val suffix = "_$oldId"
            val puts = LinkedHashMap<String, String>()
            val removes = HashSet<String>()
            for (storedKey in kv.keys()) {
                if (!storedKey.endsWith(suffix)) continue
                val prefix = storedKey.substring(
                    0, storedKey.length - suffix.length)
                // Only THIS widget's own keys migrate; an unrelated key that
                // merely ends in "_\d" must never follow.
                if (prefix !in KEYS) continue
                val value = kv.getString(storedKey) ?: continue
                puts["${prefix}_$newId"] = value
                removes.add(storedKey)
            }
            if (puts.isNotEmpty() || removes.isNotEmpty()) {
                kv.transact(puts, removes)
            }
        }
    }

    /** Drop every key for one widget when it is removed from the home screen. */
    fun remove(id: Int) {
        synchronized(LOCK) {
            val removes = HashSet<String>(KEYS.size)
            for (name in KEYS) {
                removes.add(key(name, id))
            }
            kv.transact(emptyMap(), removes)
        }
    }

    // Legacy single-field getters, kept for callers that only need one
    // field; each is a one-field projection of snapshot().

    fun token(id: Int): String? = snapshot(id).token

    fun tokenId(id: Int): Int = snapshot(id).tokenId

    fun portfolioName(id: Int): String? = snapshot(id).portfolioName

    /** The server origin this widget's token was issued for. A repointed
     * server therefore cannot be fetched with a stale token. */
    fun origin(id: Int): String? = snapshot(id).origin

    fun payload(id: Int): String? = snapshot(id).payload

    fun fetchedAt(id: Int): Long = snapshot(id).fetchedAt

    fun attemptFailed(id: Int): Boolean = snapshot(id).attemptFailed

    private fun currentGeneration(id: Int): Int =
        kv.getString(key("gen", id))?.toIntOrNull() ?: 0

    private fun isCurrent(id: Int, generation: Int, token: String, origin: String): Boolean {
        val current = snapshot(id)
        return current.generation == generation &&
            current.token == token &&
            current.origin == origin
    }

    private fun key(name: String, id: Int) = "${name}_$id"

    companion object {
        const val PREFS_NAME = "portfoliarr_widget"

        /** Guards every WidgetStore mutation (and the compare-half of each
         * conditional write). Reentrant: synchronized blocks may nest. */
        val LOCK = Any()

        private val KEYS = listOf(
            "token", "token_id", "name", "origin", "payload", "fetched_at", "failed", "gen",
        )
    }
}
