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
    fun transact(puts: Map<String, String>, removes: Set<String>)
    fun keys(): Set<String>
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

    override fun transact(puts: Map<String, String>, removes: Set<String>) {
        val editor = prefs.edit()
        for ((key, value) in puts) {
            editor.putString(key, value)
        }
        for (key in removes) {
            editor.remove(key)
        }
        editor.commit()
    }

    override fun keys(): Set<String> = HashSet(prefs.all.keys)
}
