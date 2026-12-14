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

    /** Any other non-2xx reply. */
    class ApiException(val code: Int) : Exception("HTTP $code")

    private const val TIMEOUT_MS = 15_000
    private const val BEARER_PREFIX = "Bearer "

    // A response body larger than this is never a widget payload we can
    // paint; reading unbounded would let a hostile or broken server OOM a
    // background worker. The whole read also has a hard deadline on top of
    // the per-socket timeouts, so a slow-drip server cannot park the
    // worker forever.
    private const val MAX_BODY_BYTES = 256 * 1024
    private const val BODY_DEADLINE_MS = 60_000L

    fun listPortfolios(baseUrl: String, cookieHeader: String): List<PortfolioRef> {
        val body = get("${base(baseUrl)}/api/portfolios", cookieHeader)
        val array = JSONArray(body)
        return (0 until array.length()).map { index ->
            val item = array.getJSONObject(index)
            PortfolioRef(item.getInt("id"), item.getString("name"))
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
            json.getInt("id"),
            json.getString("token"),
            json.getString("portfolio_name"),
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
            json.getInt("id"),
            json.getString("token"),
            "Watchlist",
        )
    }

    /** The watchlist widget's read path (#59): bearer token only. */
    fun fetchWatchlist(baseUrl: String, token: String): String {
        val connection = open("${base(baseUrl)}/api/widget/watchlist")
        connection.setRequestProperty("Accept", "application/json")
        connection.setRequestProperty("Authorization", BEARER_PREFIX + token)
        return read(connection)
    }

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
                status in 300..399 -> throw ApiException(status)
                status !in 200..299 -> throw ApiException(status)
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

    private fun base(baseUrl: String) = baseUrl.trimEnd('/')
}
