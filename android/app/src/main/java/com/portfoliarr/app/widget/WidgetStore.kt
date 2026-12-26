package com.portfoliarr.app.widget

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/**
 * Encrypts widget bearer tokens at rest.
 *
 * [encrypt] returns the ciphertext payload to store after the `enc:v1:`
 * prefix, or null when encryption is unavailable (callers must then refuse
 * to save rather than fall back to plaintext). [decrypt] reverses it, or
 * returns null on any permanent failure (corrupt ciphertext, bad GCM tag,
 * invalidated key) so a snapshot simply yields a null token instead of
 * crashing a background refresh.
 */
interface TokenCipher {
    fun encrypt(plain: String): String?
    fun decrypt(payload: String): String?
}

/**
 * Android Keystore AES-256-GCM [TokenCipher] under its own dedicated alias,
 * following the same safe pattern as SecretStore: a non-exportable key
 * generated inside the TEE, with NO user-authentication binding, so
 * background WorkManager refreshes can decrypt while the phone is locked
 * (unlike the session cookie, a widget token is a scoped, revocable,
 * read-only credential and needs no prompt).
 *
 * Stored payload: Base64(IV || ciphertext-with-tag). Any failure decrypts
 * to null — corrupt data, a regenerated key, or a transient keystore error
 * must never crash the widget pipeline.
 */
class KeystoreTokenCipher : TokenCipher {

    override fun encrypt(plain: String): String? = try {
        val key = obtainKey() ?: return null
        val cipher = Cipher.getInstance(TRANSFORMATION)
        cipher.init(Cipher.ENCRYPT_MODE, key)
        val ciphertext = cipher.doFinal(plain.toByteArray(Charsets.UTF_8))
        val combined = cipher.iv + ciphertext
        Base64.encodeToString(combined, Base64.NO_WRAP)
    } catch (e: Exception) {
        null
    }

    override fun decrypt(payload: String): String? = try {
        val key = obtainKey() ?: return null
        val combined = Base64.decode(payload, Base64.NO_WRAP)
        if (combined.size <= GCM_IV_BYTES) {
            null
        } else {
            val iv = combined.copyOfRange(0, GCM_IV_BYTES)
            val ciphertext = combined.copyOfRange(GCM_IV_BYTES, combined.size)
            val cipher = Cipher.getInstance(TRANSFORMATION)
            cipher.init(
                Cipher.DECRYPT_MODE, key,
                GCMParameterSpec(GCM_TAG_BITS, iv),
            )
            String(cipher.doFinal(ciphertext), Charsets.UTF_8)
        }
    } catch (e: Exception) {
        // Corrupt ciphertext, bad GCM tag, permanently invalidated key, or
        // a transient keystore failure: all surface as "no token" rather
        // than an exception in a background worker or renderer.
        null
    }

    private fun obtainKey(): SecretKey? = try {
        val keyStore = KeyStore.getInstance(PROVIDER).apply { load(null) }
        (keyStore.getKey(KEY_ALIAS, null) as? SecretKey) ?: generateKey()
    } catch (e: Exception) {
        null
    }

    private fun generateKey(): SecretKey {
        val generator = KeyGenerator.getInstance(
            KeyProperties.KEY_ALGORITHM_AES, PROVIDER,
        )
        generator.init(
            KeyGenParameterSpec.Builder(
                KEY_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
            )
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .build(),
        )
        // generateKey() registers the entry under KEY_ALIAS itself; calling
        // setEntry on top throws on a real device (see SecretStore).
        return generator.generateKey()
    }

    private companion object {
        const val PROVIDER = "AndroidKeyStore"
        const val KEY_ALIAS = "portfoliarr_widget_token_key"
        const val TRANSFORMATION = "AES/GCM/NoPadding"
        const val GCM_TAG_BITS = 128
        const val GCM_IV_BYTES = 12
    }
}

/**
 * Per-widget configuration and cache (#51).
 *
 * The Android launcher can host several widget instances, each bound to its
 * own portfolio, so every value is keyed by appWidgetId. The token is a
 * scoped, revocable, read-only credential — not the session — and it must be
 * readable by a background worker with no prompt, so it is encrypted at
 * rest under a dedicated non-auth-bound keystore key (see
 * [KeystoreTokenCipher]) rather than the biometric session key, which
 * would make the widget unable to refresh while the phone is locked.
 * Values are stored with an `enc:v1:` prefix; legacy plaintext tokens from
 * older builds still read, and every new save encrypts. These preferences
 * are excluded from Android backup (the widget prefs file is named in the
 * manifest's backup exclusions), so a restored backup can never resurrect
 * a token onto a different device or a stale server origin.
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
class WidgetStore internal constructor(
    private val kv: KeyValueStore,
    private val tokenCipher: TokenCipher,
) {

    constructor(context: Context) : this(
        SharedPreferencesKeyValueStore(
            context.applicationContext.getSharedPreferences(
                PREFS_NAME, Context.MODE_PRIVATE)),
        KeystoreTokenCipher(),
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
            token = decodeToken(kv.getString(key("token", id))),
            tokenId = kv.getString(key("token_id", id))?.toIntOrNull() ?: -1,
            portfolioName = kv.getString(key("name", id)),
            origin = kv.getString(key("origin", id)),
            payload = kv.getString(key("payload", id)),
            fetchedAt = kv.getString(key("fetched_at", id))?.toLongOrNull() ?: 0L,
            attemptFailed = kv.getString(key("failed", id)) == "true",
            generation = kv.getString(key("gen", id))?.toIntOrNull() ?: 0,
        )
    }

    /**
     * Store a widget's config with its token encrypted at rest. Returns
     * whether the synchronous commit (and the encryption) succeeded, so
     * the connect flow can fail loudly instead of losing the token.
     */
    fun saveConfig(
        id: Int,
        token: String,
        tokenId: Int,
        portfolioName: String,
        origin: String,
    ): Boolean = synchronized(LOCK) {
        val encrypted = tokenCipher.encrypt(token)?.let { ENCRYPTED_PREFIX + it }
            ?: return@synchronized false
        val generation = currentGeneration(id)
        kv.transact(
            puts = mapOf(
                key("token", id) to encrypted,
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

    /**
     * Atomically remove every widget key for every widget id, in one
     * batch under [LOCK] (e.g. "Forget this phone" in SessionControl).
     * Returns whether the synchronous commit landed. Unrelated keys in
     * the same preferences file are left alone.
     */
    fun clearAll(): Boolean = synchronized(LOCK) {
        val removes = HashSet<String>()
        for (storedKey in kv.keys()) {
            val separator = storedKey.lastIndexOf('_')
            if (separator <= 0) continue
            if (storedKey.substring(0, separator) !in KEYS) continue
            if (storedKey.substring(separator + 1).toIntOrNull() == null) continue
            removes.add(storedKey)
        }
        kv.transact(emptyMap(), removes)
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

    /**
     * Decrypt a stored token value. `enc:v1:`-prefixed values go through
     * [tokenCipher] (null on permanent decryption failure); anything else
     * is a legacy plaintext token from an older build and reads as-is, so
     * an upgrade never strands a configured widget.
     */
    private fun decodeToken(stored: String?): String? {
        if (stored == null) return null
        return if (stored.startsWith(ENCRYPTED_PREFIX)) {
            tokenCipher.decrypt(stored.removePrefix(ENCRYPTED_PREFIX))
        } else {
            stored
        }
    }

    private fun key(name: String, id: Int) = "${name}_$id"

    companion object {
        const val PREFS_NAME = "portfoliarr_widget"

        /** Prefix marking a token value encrypted by [TokenCipher]. */
        const val ENCRYPTED_PREFIX = "enc:v1:"

        /** Guards every WidgetStore mutation (and the compare-half of each
         * conditional write). Reentrant: synchronized blocks may nest. */
        val LOCK = Any()

        private val KEYS = listOf(
            "token", "token_id", "name", "origin", "payload", "fetched_at", "failed", "gen",
        )
    }
}
