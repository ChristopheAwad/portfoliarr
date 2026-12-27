package com.portfoliarr.app.widget

import android.content.SharedPreferences

/**
 * The string key-value storage behind [WidgetStore].
 *
 * The widget store used to talk to SharedPreferences directly, which made
 * its compare-and-write generation logic impossible to exercise on a plain
 * JVM. This tiny seam is the whole surface WidgetStore needs: read a
 * string, apply one atomic batch of puts/removes, and list keys. Every
 * value is a String; numbers and booleans are encoded by the caller.
 */
interface KeyValueStore {
    fun getString(key: String): String?

    /**
     * Apply [puts] and [removes] as one batch. Returns whether the write
     * landed durably (the synchronous `commit()` result), so callers can
     * tell the user a save failed instead of silently losing it.
     */
    fun transact(puts: Map<String, String>, removes: Set<String>): Boolean
    fun keys(): Set<String>
}

/**
 * Plain in-memory [KeyValueStore] for JVM tests and previews.
 *
 * [commitFails] simulates a failed synchronous commit: [transact] then
 * applies nothing and returns false, exactly like a disk-full commit.
 */
class InMemoryKeyValueStore(var commitFails: Boolean = false) : KeyValueStore {
    private val map = HashMap<String, String>()

    override fun getString(key: String): String? = map[key]

    override fun transact(puts: Map<String, String>, removes: Set<String>): Boolean {
        if (commitFails) return false
        for (key in removes) map.remove(key)
        map.putAll(puts)
        return true
    }

    override fun keys(): Set<String> = map.keys.toSet()
}

/**
 * SharedPreferences-backed [KeyValueStore].
 *
 * [transact] uses ONE editor and `commit()` (synchronous durability) rather
 * than `apply()`: token and config writes must survive a process death the
 * moment the connect screen closes, not whenever the async writer feels
 * like it. Reads tolerate values written by older builds, which stored
 * ints/longs/booleans natively: any non-string value is rendered with
 * `toString()` so WidgetStore's string parsing sees the same digits.
 */
class SharedPreferencesKeyValueStore(
    private val prefs: SharedPreferences,
) : KeyValueStore {

    override fun getString(key: String): String? =
        when (val value = prefs.all[key]) {
            null -> null
            is String -> value
            else -> value.toString()
        }

    override fun transact(puts: Map<String, String>, removes: Set<String>): Boolean {
        val editor = prefs.edit()
        for ((key, value) in puts) {
            editor.putString(key, value)
        }
        for (key in removes) {
            editor.remove(key)
        }
        return editor.commit()
    }

    override fun keys(): Set<String> = HashSet(prefs.all.keys)
}
