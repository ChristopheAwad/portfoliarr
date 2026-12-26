package com.portfoliarr.app.widget

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.BufferedInputStream
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.net.URI

/**
 * Behavioral JVM tests for [WidgetApi] against a real loopback HTTP server.
 * The stub is a small self-contained `java.net.ServerSocket` HTTP/1.1
 * server (127.0.0.1:0, only `java.net.*` / `java.io.*`) because the JDK
 * built-in HTTP server is absent from `android.jar`, against which these
 * unit tests compile — no device, no Robolectric, no new dependency. These
 * pin the wire contract the widget relies on: bearer-only reads,
 * cookie-only connect calls, redirects never followed with a credential
 * attached, bounded bodies, and the exact exception mapping
 * (401 / ApiException / scope mismatch) the workers and config screens
 * branch on.
 */
class WidgetApiBehaviorTest {

    private data class Captured(
        val method: String,
        val path: String,
        val authorization: String?,
        val cookie: String?,
        val body: String,
    )

    /** Case-insensitive header map mirroring the `getFirst` shape the tests use. */
    private class StubHeaders {
        private val values = LinkedHashMap<String, String>()

        fun set(name: String, value: String) {
            values[name.lowercase()] = value
        }

        fun getFirst(name: String): String? = values[name.lowercase()]

        val entries: Set<Map.Entry<String, String>> get() = values.entries
    }

    /**
     * One parsed HTTP/1.1 request plus the buffered response the responder
     * fills in. The body is buffered and flushed as a single
     * `Connection: close` reply when handling finishes, so the client never
     * waits on a keep-alive socket this stub does not implement.
     */
    private class StubExchange(
        val requestMethod: String,
        val requestURI: URI,
        val requestHeaders: StubHeaders,
        val requestBody: InputStream,
        private val output: OutputStream,
    ) {
        val responseHeaders = StubHeaders()
        val responseBody = ByteArrayOutputStream()
        private var statusCode: Int = 200
        private var responseLength: Long = 0

        fun sendResponseHeaders(code: Int, length: Long) {
            statusCode = code
            responseLength = length
        }

        /** Write the status line, headers, `Content-Length` (0 for a 204
         *  declared with length -1) and the buffered body bytes. */
        fun finish() {
            val bodyBytes = responseBody.toByteArray()
            val head = StringBuilder()
            head.append("HTTP/1.1 ").append(statusCode).append(' ')
                .append(reasonPhrase(statusCode)).append("\r\n")
            for ((name, value) in responseHeaders.entries) {
                head.append(name).append(": ").append(value).append("\r\n")
            }
            val length = if (responseLength < 0) 0L else responseLength
            head.append("Content-Length: ").append(length).append("\r\n")
            head.append("Connection: close\r\n\r\n")
            output.write(head.toString().toByteArray(Charsets.US_ASCII))
            if (responseLength >= 0) output.write(bodyBytes)
            output.flush()
        }

        private fun reasonPhrase(code: Int): String = when (code) {
            200 -> "OK"
            201 -> "Created"
            204 -> "No Content"
            301 -> "Moved Permanently"
            302 -> "Found"
            400 -> "Bad Request"
            401 -> "Unauthorized"
            403 -> "Forbidden"
            404 -> "Not Found"
            409 -> "Conflict"
            429 -> "Too Many Requests"
            500 -> "Internal Server Error"
            else -> "Status"
        }
    }

    private class TestServer(
        private val responder: (StubExchange) -> Unit,
    ) : AutoCloseable {
        val captured = mutableListOf<Captured>()
        private val serverSocket =
            ServerSocket(0, 50, InetAddress.getByName("127.0.0.1"))

        @Volatile
        private var closed = false
        private val thread: Thread

        val baseUrl: String get() = "http://127.0.0.1:${serverSocket.localPort}"

        init {
            thread = Thread {
                while (!closed) {
                    try {
                        val socket = serverSocket.accept()
                        try {
                            handle(socket)
                        } catch (_: Exception) {
                            // A client that hung up mid-reply (oversize test)
                            // must not kill the stub for the next request.
                        } finally {
                            try {
                                socket.close()
                            } catch (_: Exception) {
                            }
                        }
                    } catch (_: Exception) {
                        if (closed) break
                    }
                }
            }
            thread.isDaemon = true
            thread.start()
        }

        private fun handle(socket: Socket) {
            socket.soTimeout = 15_000
            val input = BufferedInputStream(socket.getInputStream())
            val requestLine = readLine(input) ?: return
            val parts = requestLine.split(' ')
            if (parts.size < 2) return
            val method = parts[0]
            val target = parts[1]
            val headers = StubHeaders()
            while (true) {
                val line = readLine(input) ?: break
                if (line.isEmpty()) break
                val colon = line.indexOf(':')
                if (colon > 0) {
                    headers.set(
                        line.substring(0, colon).trim(),
                        line.substring(colon + 1).trim(),
                    )
                }
            }
            val capturedBody: ByteArray = if (
                headers.getFirst("Transfer-Encoding")
                    ?.contains("chunked", ignoreCase = true) == true
            ) {
                // HttpURLConnection POSTs without a fixed length arrive
                // chunked: dechunk before capture so body assertions see
                // the JSON the client sent.
                val out = ByteArrayOutputStream()
                while (true) {
                    val sizeLine = readLine(input) ?: break
                    val size =
                        sizeLine.substringBefore(';').trim().toIntOrNull(16) ?: 0
                    if (size == 0) {
                        while (true) {
                            val trailer = readLine(input)
                            if (trailer.isNullOrEmpty()) break
                        }
                        break
                    }
                    out.write(readExactly(input, size))
                    readLine(input) // trailing CRLF after the chunk data
                }
                out.toByteArray()
            } else {
                val contentLength =
                    headers.getFirst("Content-Length")?.toIntOrNull() ?: 0
                if (contentLength > 0) readExactly(input, contentLength)
                else ByteArray(0)
            }
            val path = URI.create(target).path ?: target.substringBefore('?')
            synchronized(captured) {
                captured.add(
                    Captured(
                        method = method,
                        path = path,
                        authorization = headers.getFirst("Authorization"),
                        cookie = headers.getFirst("Cookie"),
                        body = capturedBody.toString(Charsets.UTF_8),
                    ),
                )
            }
            val exchange = StubExchange(
                requestMethod = method,
                requestURI = URI.create(target),
                requestHeaders = headers,
                requestBody = ByteArrayInputStream(capturedBody),
                output = socket.getOutputStream(),
            )
            responder(exchange)
            exchange.finish()
        }

        /** Read up to [count] bytes (fewer only at end of stream). */
        private fun readExactly(input: InputStream, count: Int): ByteArray {
            val bytes = ByteArray(count)
            var read = 0
            while (read < count) {
                val n = input.read(bytes, read, count - read)
                if (n == -1) break
                read += n
            }
            return bytes.copyOf(read)
        }

        private fun readLine(input: InputStream): String? {
            val out = ByteArrayOutputStream()
            while (true) {
                val b = input.read()
                if (b == -1) return if (out.size() == 0) null else finishLine(out)
                if (b == '\n'.code) return finishLine(out)
                out.write(b)
            }
        }

        private fun finishLine(out: ByteArrayOutputStream): String {
            var bytes = out.toByteArray(Charsets.US_ASCII)
            if (bytes.isNotEmpty() && bytes[bytes.size - 1] == '\r'.code.toByte()) {
                bytes = bytes.copyOf(bytes.size - 1)
            }
            return String(bytes, Charsets.US_ASCII)
        }

        override fun close() {
            closed = true
            try {
                serverSocket.close()
            } catch (_: Exception) {
            }
            try {
                thread.join(2_000)
            } catch (_: InterruptedException) {
            }
        }
    }

    private fun respond(
        exchange: StubExchange,
        code: Int,
        body: String = "",
        headers: Map<String, String> = emptyMap(),
    ) {
        val bytes = body.toByteArray(Charsets.UTF_8)
        for ((name, value) in headers) exchange.responseHeaders.set(name, value)
        if (code == 204) {
            exchange.sendResponseHeaders(code, -1)
        } else {
            exchange.sendResponseHeaders(code, bytes.size.toLong())
            exchange.responseBody.use { it.write(bytes) }
        }
    }

    private fun respondBytes(exchange: StubExchange, code: Int, bytes: ByteArray) {
        exchange.sendResponseHeaders(code, bytes.size.toLong())
        exchange.responseBody.use { it.write(bytes) }
    }

    @Test
    fun fetchSummary200SendsBearerOnly() {
        val payload = """{"portfolio_name":"Main","currency":"CAD"}"""
        TestServer { respond(it, 200, payload) }.use { server ->
            assertEquals(payload, WidgetApi.fetchSummary(server.baseUrl, "tok-123"))
            val hit = server.captured.single()
            assertEquals("GET", hit.method)
            assertEquals("/api/widget/summary", hit.path)
            assertEquals("Bearer tok-123", hit.authorization)
            assertNull(hit.cookie)
        }
    }

    @Test
    fun fetchWatchlist200SendsBearerOnly() {
        val payload = """{"symbols":[],"quotes":[],"truncated_count":0}"""
        TestServer { respond(it, 200, payload) }.use { server ->
            assertEquals(payload, WidgetApi.fetchWatchlist(server.baseUrl, "tok-wl"))
            val hit = server.captured.single()
            assertEquals("/api/widget/watchlist", hit.path)
            assertEquals("Bearer tok-wl", hit.authorization)
            assertNull(hit.cookie)
        }
    }

    @Test
    fun unauthorized401MapsToUnauthorizedException() {
        TestServer { respond(it, 401, """{"error":"authentication required"}""") }.use { server ->
            assertThrows(WidgetApi.UnauthorizedException::class.java) {
                WidgetApi.fetchSummary(server.baseUrl, "tok")
            }
            assertThrows(WidgetApi.UnauthorizedException::class.java) {
                WidgetApi.fetchWatchlist(server.baseUrl, "tok")
            }
            assertThrows(WidgetApi.UnauthorizedException::class.java) {
                WidgetApi.listPortfolios(server.baseUrl, "session=abc")
            }
            assertThrows(WidgetApi.UnauthorizedException::class.java) {
                WidgetApi.deleteToken(server.baseUrl, "session=abc", 3)
            }
        }
    }

    @Test
    fun redirectIsNotFollowedWithBearer() {
        TestServer { exchange ->
            if (exchange.requestURI.path == "/api/widget/summary") {
                respond(exchange, 302, "", mapOf("Location" to "/target"))
            } else {
                respond(exchange, 200, """{"hopped":true}""")
            }
        }.use { server ->
            val error = assertThrows(WidgetApi.ApiException::class.java) {
                WidgetApi.fetchSummary(server.baseUrl, "tok-secret")
            }
            assertEquals(302, error.code)
            // The redirect target was never requested: the credential was
            // not replayed to a second hop.
            assertEquals(listOf("/api/widget/summary"), server.captured.map { it.path })
        }
    }

    @Test
    fun redirectIsNotFollowedWithCookie() {
        TestServer { exchange ->
            if (exchange.requestURI.path == "/api/portfolios") {
                respond(exchange, 301, "", mapOf("Location" to "/target"))
            } else {
                respond(exchange, 200, "[]")
            }
        }.use { server ->
            val error = assertThrows(WidgetApi.ApiException::class.java) {
                WidgetApi.listPortfolios(server.baseUrl, "session=secret")
            }
            assertEquals(301, error.code)
            assertEquals(listOf("/api/portfolios"), server.captured.map { it.path })
            assertEquals("session=secret", server.captured.single().cookie)
            assertNull(server.captured.single().authorization)
        }
    }

    @Test
    fun rateLimited429ParsesRetryAfterAndError() {
        TestServer {
            respond(it, 429, """{"error":"slow down"}""", mapOf("Retry-After" to "7"))
        }.use { server ->
            val error = assertThrows(WidgetApi.ApiException::class.java) {
                WidgetApi.fetchSummary(server.baseUrl, "tok")
            }
            assertEquals(429, error.code)
            assertEquals(7L, error.retryAfterSeconds)
            assertEquals("slow down", error.serverError)
        }
    }

    @Test
    fun jsonErrorBodyIsExtractedOn4xx() {
        TestServer { respond(it, 403, """{"error":"forbidden origin"}""") }.use { server ->
            val error = assertThrows(WidgetApi.ApiException::class.java) {
                WidgetApi.fetchSummary(server.baseUrl, "tok")
            }
            assertEquals(403, error.code)
            assertEquals("forbidden origin", error.serverError)
            assertNull(error.retryAfterSeconds)
        }
    }

    @Test
    fun oversizeBodyIsRejected() {
        TestServer { respondBytes(it, 200, ByteArray(256 * 1024 + 1) { 'a'.code.toByte() }) }
            .use { server ->
                val error = assertThrows(WidgetApi.ApiException::class.java) {
                    WidgetApi.fetchSummary(server.baseUrl, "tok")
                }
                assertEquals(0, error.code)
            }
    }

    @Test
    fun deleteToken204And404AreBothSuccess() {
        TestServer { exchange ->
            if (exchange.requestURI.path.endsWith("/3")) {
                respond(exchange, 204)
            } else {
                respond(exchange, 404, """{"error":"token not found"}""")
            }
        }.use { server ->
            WidgetApi.deleteToken(server.baseUrl, "session=abc", 3) // must not throw
            WidgetApi.deleteToken(server.baseUrl, "session=abc", 99) // must not throw
            assertEquals(listOf("DELETE", "DELETE"), server.captured.map { it.method })
            assertTrue(server.captured.all { it.cookie == "session=abc" })
        }
    }

    @Test
    fun listPortfoliosSkipsSingleMalformedEntries() {
        val body = """[{"id":1,"name":"Main"},{"id":"2","name":"Quoted"},{"id":3},""" +
            """{"id":4,"name":"  "},{"id":5.5,"name":"Fractional"},null,"junk",""" +
            """{"id":6,"name":"Second"}]"""
        TestServer { respond(it, 200, body) }.use { server ->
            assertEquals(
                listOf(
                    WidgetApi.PortfolioRef(1, "Main"),
                    WidgetApi.PortfolioRef(6, "Second"),
                ),
                WidgetApi.listPortfolios(server.baseUrl, "session=abc"),
            )
        }
    }

    @Test
    fun createToken200ReturnsCreatedTokenWithCookieOnly() {
        TestServer {
            respond(
                it, 201,
                """{"id":9,"token":"tok-new","portfolio_name":"Main","scope":"portfolio"}""",
            )
        }.use { server ->
            val created = WidgetApi.createToken(server.baseUrl, "session=abc", 4)
            assertEquals(WidgetApi.CreatedToken(9, "tok-new", "Main"), created)
            val hit = server.captured.single()
            assertEquals("POST", hit.method)
            assertEquals("/api/widget/tokens", hit.path)
            assertEquals("session=abc", hit.cookie)
            assertNull(hit.authorization)
            assertTrue(hit.body.contains(""""portfolio_id":4"""))
        }
    }

    @Test
    fun createTokenScopeMismatchIsRejected() {
        TestServer {
            respond(
                it, 201,
                """{"id":9,"token":"tok-new","portfolio_name":"Main","scope":"watchlist"}""",
            )
        }.use { server ->
            val error = assertThrows(IOException::class.java) {
                WidgetApi.createToken(server.baseUrl, "session=abc", 4)
            }
            assertEquals("unexpected token scope", error.message)
        }
    }

    @Test
    fun createWatchlistTokenScopeMismatchIsRejected() {
        TestServer {
            respond(
                it, 201,
                """{"id":9,"token":"tok-new","scope":"portfolio","portfolio_name":"Main"}""",
            )
        }.use { server ->
            val error = assertThrows(IOException::class.java) {
                WidgetApi.createWatchlistToken(server.baseUrl, "session=abc")
            }
            assertEquals("unexpected token scope", error.message)
        }
    }
}
