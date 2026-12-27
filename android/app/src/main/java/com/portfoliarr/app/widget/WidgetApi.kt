package com.portfoliarr.app.widget

import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL

/**
 * The widget's two HTTP conversations (#51), kept in one small class:
 *
 *   * the CONNECT path, which speaks to the normal session-authenticated
 *     API using the app's saved cookie (list portfolios, mint a token) —
 *     only the config screen calls these;
 *   * the READ path, `fetchSummary`, which presents ONLY the scoped bearer
 *     token and touches /api/widget/summary and nothing else.
 *
 * HttpURLConnection + org.json on purpose: no new network dependency, the
 * same stack as the update checker. Every call has bounded timeouts so a
 * dead server cannot hang a worker. Nothing here logs the cookie or token.
 */
object WidgetApi {

    data class PortfolioRef(val id: Int, val name: String)

    data class CreatedToken(val id: Int, val token: String, val portfolioName: String)

    /** The server rejected the credential (401): expired session during
     * connect, or a revoked widget token during fetch. Never retryable. */
    class UnauthorizedException : Exception("unauthorized")

    /** One row of GET /api/widget/tokens (no plaintext credential). */
    data class TokenRef(
        val id: Int,
        val portfolioId: Int?,
        val scope: String?,
        val portfolioName: String?,
    )

    /** Any other non-2xx reply. [serverError] is the bounded JSON `error`
     * field when the server sent one; [retryAfterSeconds] is the parsed
     * Retry-After header (integer seconds) on a 429, when present. */
    class ApiException(
        val code: Int,
        val retryAfterSeconds: Long? = null,
        val serverError: String? = null,
    ) : Exception("HTTP $code")

    private const val TIMEOUT_MS = 15_000
    private const val BEARER_PREFIX = "Bearer "

    // A response body larger than this is never a widget payload we can
    // paint; reading unbounded would let a hostile or broken server OOM a
    // background worker. The whole read also has a hard deadline on top of
    // the per-socket timeouts, so a slow-drip server cannot park the
    // worker forever.
    private const val MAX_BODY_BYTES = 256 * 1024
    private const val MAX_ERROR_BYTES = 16 * 1024
    private const val BODY_DEADLINE_MS = 60_000L

    fun listPortfolios(baseUrl: String, cookieHeader: String): List<PortfolioRef> {
        val body = get("${base(baseUrl)}/api/portfolios", cookieHeader)
        val array = JSONArray(body)
        // Raw opt reads only: one malformed entry is skipped, never allowed
        // to sink the whole list (a coercing getter would also accept a
        // quoted number, which must not pass as an id).
        val result = ArrayList<PortfolioRef>()
        for (index in 0 until array.length()) {
            val item = array.opt(index) as? JSONObject ?: continue
            val id = integralId(item.opt("id")) ?: continue
            val name = item.opt("name") as? String ?: continue
            if (name.isBlank()) continue
            result.add(PortfolioRef(id, name))
        }
        return result
    }

    /** GET /api/widget/tokens: this user's token rows (never plaintext). */
    fun listTokens(baseUrl: String, cookieHeader: String): List<TokenRef> {
        val body = get("${base(baseUrl)}/api/widget/tokens", cookieHeader)
        val array = JSONArray(body)
        val result = ArrayList<TokenRef>()
        for (index in 0 until array.length()) {
            val item = array.opt(index) as? JSONObject ?: continue
            val id = integralId(item.opt("id")) ?: continue
            result.add(
                TokenRef(
                    id = id,
                    portfolioId = integralId(item.opt("portfolio_id")),
                    scope = item.opt("scope") as? String,
                    portfolioName = item.opt("portfolio_name") as? String,
                ),
            )
        }
        return result
    }

    /**
     * DELETE /api/widget/tokens/<id>: revoke one token. A 204 (revoked)
     * and a 404 (already gone / another user's) both mean "no such token
     * any more" and are success here — this is best-effort cleanup.
     */
    fun deleteToken(serverUrl: String, cookieHeader: String, tokenId: Int) {
        val connection = open("${base(serverUrl)}/api/widget/tokens/$tokenId")
        connection.requestMethod = "DELETE"
        connection.setRequestProperty("Accept", "application/json")
        connection.setRequestProperty("Cookie", cookieHeader)
        connection.setRequestProperty("Origin", base(serverUrl))
        try {
            val status = connection.responseCode
            when {
                status == HttpURLConnection.HTTP_UNAUTHORIZED ->
                    throw UnauthorizedException()
                status == 204 || status == 404 -> Unit
                status in 200..299 -> Unit
                else -> throw apiException(connection, status)
            }
        } finally {
            connection.disconnect()
        }
    }

    fun createToken(
        baseUrl: String,
        cookieHeader: String,
        portfolioId: Int,
        replaceTokenId: Int? = null,
    ): CreatedToken {
        val body = JSONObject().put("portfolio_id", portfolioId)
        if (replaceTokenId != null) {
            body.put("replace_token_id", replaceTokenId)
        }
        val json = post(
            "${base(baseUrl)}/api/widget/tokens",
            cookieHeader,
            body.toString(),
        )
        return CreatedToken(
            createdId(json, "portfolio"),
            createdToken(json),
            (json.opt("portfolio_name") as? String)?.takeIf { it.isNotBlank() }
                ?: throw IOException("missing portfolio_name"),
        )
    }

    fun fetchSummary(baseUrl: String, token: String): String {
        val connection = open("${base(baseUrl)}/api/widget/summary")
        connection.setRequestProperty("Accept", "application/json")
        connection.setRequestProperty("Authorization", BEARER_PREFIX + token)
        return read(connection)
    }

    /**
     * The watchlist widget's connect step (#59): mint a user-scoped token.
     * No portfolio is picked — the watchlist belongs to the signed-in person.
     */
    fun createWatchlistToken(
        baseUrl: String,
        cookieHeader: String,
        replaceTokenId: Int? = null,
    ): CreatedToken {
        val body = JSONObject().put("scope", "watchlist")
        if (replaceTokenId != null) {
            body.put("replace_token_id", replaceTokenId)
        }
        val json = post(
            "${base(baseUrl)}/api/widget/tokens",
            cookieHeader,
            body.toString(),
        )
        return CreatedToken(
            createdId(json, "watchlist"),
            createdToken(json),
            (json.opt("portfolio_name") as? String)?.takeIf { it.isNotBlank() }
                ?: "Watchlist",
        )
    }

    /** The watchlist widget's read path (#59): bearer token only. */
    fun fetchWatchlist(baseUrl: String, token: String): String {
        val connection = open("${base(baseUrl)}/api/widget/watchlist")
        connection.setRequestProperty("Accept", "application/json")
        connection.setRequestProperty("Authorization", BEARER_PREFIX + token)
        return read(connection)
    }

    /** A positive whole JSON number as an Int id, or null. Booleans and
     * strings are not Numbers, so a quoted/mistyped id can never pass. */
    private fun integralId(raw: Any?): Int? {
        val number = raw as? Number ?: return null
        val value = number.toDouble()
        if (!value.isFinite() || value % 1.0 != 0.0) return null
        if (value < 1.0 || value > Int.MAX_VALUE) return null
        return value.toInt()
    }

    /** Verify a creation reply's scope is the one this caller asked for. */
    private fun createdId(json: JSONObject, expectedScope: String): Int {
        val scope = json.opt("scope") as? String
        if (scope != expectedScope) {
            throw IOException("unexpected token scope")
        }
        return integralId(json.opt("id"))
            ?: throw IOException("missing token id")
    }

    private fun createdToken(json: JSONObject): String =
        (json.opt("token") as? String)?.takeIf { it.isNotBlank() }
            ?: throw IOException("missing token")

    private fun get(url: String, cookieHeader: String): String {
        val connection = open(url)
        connection.setRequestProperty("Accept", "application/json")
        connection.setRequestProperty("Cookie", cookieHeader)
        return read(connection)
    }

    private fun post(url: String, cookieHeader: String, body: String): JSONObject {
        val connection = open(url)
        connection.requestMethod = "POST"
        connection.doOutput = true
        connection.setRequestProperty("Accept", "application/json")
        connection.setRequestProperty("Content-Type", "application/json")
        connection.setRequestProperty("Cookie", cookieHeader)
        try {
            connection.outputStream.use { it.write(body.toByteArray(Charsets.UTF_8)) }
            return JSONObject(read(connection))
        } finally {
            connection.disconnect()
        }
    }

    private fun open(url: String): HttpURLConnection {
        val connection = URL(url).openConnection() as HttpURLConnection
        connection.connectTimeout = TIMEOUT_MS
        connection.readTimeout = TIMEOUT_MS
        // A widget payload/token reply must never come from an HTTP cache:
        // a cached 200 would paint stale numbers as fresh and a cached
        // creation reply could replay a spent token.
        connection.useCaches = false
        connection.setRequestProperty("Cache-Control", "no-cache")
        // Redirects are never followed: a 3xx is a server answer we report
        // as ApiException, not a hop to chase with a credential attached.
        connection.instanceFollowRedirects = false
        return connection
    }

    private fun read(connection: HttpURLConnection): String {
        try {
            val status = connection.responseCode
            when {
                status == HttpURLConnection.HTTP_UNAUTHORIZED ->
                    throw UnauthorizedException()
                status !in 200..299 -> throw apiException(connection, status)
            }
            val deadlineNanos = System.nanoTime() + BODY_DEADLINE_MS * 1_000_000L
            val out = ByteArrayOutputStream()
            val buffer = ByteArray(8192)
            connection.inputStream.use { input ->
                while (true) {
                    if (System.nanoTime() > deadlineNanos) {
                        throw IOException("deadline exceeded")
                    }
                    val readNow = input.read(buffer)
                    if (readNow == -1) break
                    if (out.size() + readNow > MAX_BODY_BYTES) {
                        throw ApiException(0)
                    }
                    out.write(buffer, 0, readNow)
                    if (System.nanoTime() > deadlineNanos) {
                        throw IOException("deadline exceeded")
                    }
                }
            }
            return String(out.toByteArray(), Charsets.UTF_8)
        } finally {
            connection.disconnect()
        }
    }

    /** Build the ApiException for a non-2xx reply: bounded `error` field
     * from the error stream (if JSON, if present) plus Retry-After. Never
     * throws — the error body is diagnostics, not payload. */
    private fun apiException(connection: HttpURLConnection, code: Int): ApiException {
        // Retry-After is only meaningful to us on a 429 (rate limited).
        val retryAfter = if (code == 429) {
            connection.getHeaderField("Retry-After")
                ?.trim()?.toLongOrNull()?.takeIf { it >= 0 }
        } else {
            null
        }
        return ApiException(code, retryAfter, readErrorField(connection))
    }

    private fun readErrorField(connection: HttpURLConnection): String? = try {
        val stream = connection.errorStream ?: return null
        val out = ByteArrayOutputStream()
        val buffer = ByteArray(4096)
        val deadlineNanos = System.nanoTime() + BODY_DEADLINE_MS * 1_000_000L
        stream.use { input ->
            while (true) {
                if (System.nanoTime() > deadlineNanos) break
                val readNow = input.read(buffer)
                if (readNow == -1) break
                if (out.size() + readNow > MAX_ERROR_BYTES) break
                out.write(buffer, 0, readNow)
            }
        }
        val text = String(out.toByteArray(), Charsets.UTF_8)
        (JSONObject(text).opt("error") as? String)?.takeIf { it.isNotBlank() }
    } catch (_: Exception) {
        null
    }

    private fun base(baseUrl: String) = baseUrl.trimEnd('/')
}
