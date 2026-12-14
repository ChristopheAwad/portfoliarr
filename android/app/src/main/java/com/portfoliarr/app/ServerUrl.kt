// android/app/src/main/java/com/portfoliarr/app/ServerUrl.kt
// Pure URL validation for server and page URLs. NO android.* / androidx.*
// imports on purpose — ServerUrlTest.kt runs this on a plain JVM, and an
// android import would turn that into a test that can only ever pass on a
// real device. java.net.URI is the only parser used.
//
// Two different questions are answered here, and keeping them apart is the
// whole point:
//
//   * isAllowedServerUrl — "may the user POINT the app at this?" A user-
//     entered server URL. Plain http is only allowed to a private or local
//     host, because an http server on the public internet would send the
//     login (and session) in cleartext. https may point anywhere.
//   * isAllowedPageUrl — "may the WebView LOAD this page?" Page loads are
//     checked against the already-saved origin by the callers, so there is
//     no private-host restriction here: an already-saved public http
//     origin is grandfathered and must not be bricked mid-session by the
//     stricter server rule. Saving a NEW such origin is what the server
//     rule stops.

package com.portfoliarr.app

import java.net.URI
import java.net.URISyntaxException

object ServerUrl {

    private val SINGLE_LABEL = Regex("[a-z0-9_-]+")

    private data class ParsedUrl(
        val scheme: String,
        val host: String,
        val uri: URI,
    )

    /**
     * True when [url] may be saved as the server the app points at.
     *
     * No userinfo, query, or fragment: a server address is scheme, host,
     * optional port, and an optional path (reverse-proxy subpaths keep
     * working), nothing else. http additionally requires a private or
     * local host; https may point at any host.
     */
    fun isAllowedServerUrl(url: String?): Boolean {
        val parsed = parse(url) ?: return false
        if (parsed.uri.rawUserInfo != null) return false
        if (parsed.uri.rawQuery != null) return false
        if (parsed.uri.rawFragment != null) return false
        if (parsed.scheme == "http") {
            return isPrivateOrLocalHost(parsed.host)
        }
        return true
    }

    /**
     * True when the WebView may load [url] as a page.
     *
     * Stricter than a mere scheme check — a real host is required and
     * userinfo is rejected, so `https://trusted.example@evil.example/`
     * cannot ride in on a familiar-looking name — but deliberately looser
     * than [isAllowedServerUrl]: the path, query, and fragment of a page
     * are the server's business, and a public http origin saved before
     * the server rule existed keeps loading instead of bricking.
     */
    fun isAllowedPageUrl(url: String?): Boolean {
        val parsed = parse(url) ?: return false
        if (parsed.uri.rawUserInfo != null) return false
        return true
    }

    /**
     * True when [host] names this network, not the public internet:
     * localhost and its subdomains, loopback / unique-local / link-local
     * IPv6, a canonical private IPv4 address, a single-label hostname
     * (a bare name on the LAN, e.g. `nas`), or one of the local suffixes
     * .local, .home.arpa, .lan, .internal.
     *
     * IPv4 counts only in canonical dotted decimal — four parts, each
     * `0` or a number with no leading zero, at most 255. The alternate
     * spellings other parsers accept (`0177.0.0.1`, `0x7f000001`,
     * `192.168.1`, a single integer) are NOT private here: they are how
     * a public address disguises itself, so they answer false rather
     * than being waved through as a hostname.
     */
    fun isPrivateOrLocalHost(host: String): Boolean {
        var h = host.trim().lowercase().trim('[', ']').trimEnd('.').trim('[', ']')
        if (h.isEmpty()) return false

        if (h == "localhost" || h.endsWith(".localhost")) return true

        if (h.contains(':')) {
            return isPrivateIpv6(h)
        }

        if (h.endsWith(".local") || h.endsWith(".home.arpa") ||
            h.endsWith(".lan") || h.endsWith(".internal")
        ) {
            return true
        }

        val parts = h.split('.')
        if (parts.size == 4 && parts.all { isCanonicalOctet(it) }) {
            return isPrivateIpv4(parts.map { it.toInt() })
        }
        // Dotted and all-numeric but not canonical four-part decimal
        // ("192.168.1", "0177.0.0.1", "999.1.1.1"): an address attempt,
        // never a hostname — refuse instead of falling through.
        if (parts.size > 1 && parts.all { part ->
                part.isNotEmpty() && part.all { it in '0'..'9' }
            }
        ) {
            return false
        }

        if (h.contains('.')) return false

        // A single label with no dot is a bare LAN name ("nas", "pi4").
        // The all-numeric and 0x… exclusions keep the single-integer and
        // hex spellings of an IPv4 address ("2130706433", "0x7f000001")
        // from being waved through as one.
        if (!SINGLE_LABEL.matches(h)) return false
        if (h.all { it in '0'..'9' }) return false
        if (h.startsWith("0x")) return false
        return true
    }

    // ── Parsing ──────────────────────────────────────────────────────

    /**
     * Trim, reject interior whitespace/control characters, parse, and
     * require an http(s) scheme and a host. Returns null on any failure;
     * the callers answer false.
     *
     * The host is [URI.getHost] when the parser can read one. It is null
     * for hostnames java.net.URI refuses as a server-based authority —
     * most importantly names with an underscore (`my_host`) — so the
     * authority is then read by hand: drop any userinfo, drop the port,
     * and unwrap IPv6 brackets.
     */
    private fun parse(url: String?): ParsedUrl? {
        if (url == null) return null
        val trimmed = url.trim()
        if (trimmed.isEmpty()) return null
        if (trimmed.any { it.isWhitespace() || it.code < 0x20 || it.code in 0x7F..0x9F }) {
            return null
        }
        val uri = try {
            URI(trimmed)
        } catch (_: URISyntaxException) {
            return null
        }
        val scheme = uri.scheme?.lowercase() ?: return null
        if (scheme != "http" && scheme != "https") return null
        val host = uri.host?.takeIf { it.isNotBlank() }
            ?: hostFromAuthority(uri)
            ?: return null
        if (host.isBlank()) return null
        return ParsedUrl(scheme, host, uri)
    }

    private fun hostFromAuthority(uri: URI): String? {
        val authority = uri.rawAuthority ?: return null
        if (authority.isEmpty()) return null
        val hostPort = authority.substringAfterLast('@')
        if (hostPort.isEmpty()) return null
        val host = if (hostPort.startsWith("[")) {
            val end = hostPort.indexOf(']')
            if (end < 0) return null
            hostPort.substring(1, end)
        } else {
            hostPort.substringBefore(':')
        }
        return host.takeIf { it.isNotBlank() }
    }

    // ── Private / local host details ─────────────────────────────────

    private fun isPrivateIpv6(host: String): Boolean {
        // A zone id ("fe80::1%eth0") names an interface, not a neighbour.
        val addr = host.substringBefore('%')
        if (addr.isEmpty()) return false
        if (isIpv6Loopback(addr)) return true
        val first = firstHextet(addr) ?: return false
        // fc00::/7 unique-local: first hextet fc00..fdff.
        // fe80::/10 link-local: first hextet fe80..febf.
        return first in 0xFC00..0xFDFF || first in 0xFE80..0xFEBF
    }

    private fun isIpv6Loopback(addr: String): Boolean {
        val hextets = expandIpv6(addr) ?: return false
        return hextets.dropLast(1).all { it == 0 } && hextets.last() == 1
    }

    /**
     * The first hextet as a number, read from the text before the first
     * ':'. A leading "::" compresses leading zeros, so the first hextet
     * is 0 — which is why "::1" is loopback and never fc00/fe80 space.
     * Reading the prefix numerically (rather than matching the strings
     * "fc"/"fd"/"fe8"…) keeps an abbreviated hextet like "fe8" (0x0fe8,
     * not link-local) from qualifying.
     */
    private fun firstHextet(addr: String): Int? {
        if (addr.startsWith("::")) return 0
        val first = addr.substringBefore(':')
        if (first.isEmpty() || first.length > 4) return null
        if (!first.all { isHexDigit(it) }) return null
        return first.toInt(16)
    }

    /**
     * Expand an IPv6 address to its eight hextets, or null when the text
     * is not a well-formed address. An IPv4-embedded tail
     * ("::ffff:192.168.0.1") is not expanded — loopback-by-expansion
     * simply does not apply to it.
     */
    private fun expandIpv6(addr: String): List<Int>? {
        if (addr.contains('.')) return null
        val parts: List<String>
        val doubleColon = addr.indexOf("::")
        if (doubleColon >= 0) {
            if (addr.indexOf("::", doubleColon + 2) >= 0) return null
            val left = if (doubleColon == 0) {
                emptyList()
            } else {
                addr.substring(0, doubleColon).split(':')
            }
            val rightText = addr.substring(doubleColon + 2)
            val right = if (rightText.isEmpty()) {
                emptyList()
            } else {
                rightText.split(':')
            }
            // "::" stands for at least one hextet of zeros.
            if (left.size + right.size > 7) return null
            val missing = 8 - (left.size + right.size)
            parts = left + List(missing) { "0" } + right
        } else {
            parts = addr.split(':')
            if (parts.size != 8) return null
        }
        if (parts.any { it.isEmpty() || it.length > 4 }) return null
        if (!parts.all { part -> part.all { isHexDigit(it) } }) return null
        return parts.map { it.toInt(16) }
    }

    private fun isHexDigit(c: Char): Boolean =
        c in '0'..'9' || c in 'a'..'f'

    /** `0`, or `[1-9][0-9]*` with a value of at most 255 — no leading zeros. */
    private fun isCanonicalOctet(part: String): Boolean {
        if (part.isEmpty() || part.length > 3) return false
        if (!part.all { it in '0'..'9' }) return false
        if (part.length > 1 && part[0] == '0') return false
        return part.toInt() <= 255
    }

    private fun isPrivateIpv4(octets: List<Int>): Boolean = when {
        octets[0] == 10 -> true // 10.0.0.0/8
        octets[0] == 127 -> true // 127.0.0.0/8 (loopback)
        octets[0] == 172 && octets[1] in 16..31 -> true // 172.16.0.0/12
        octets[0] == 192 && octets[1] == 168 -> true // 192.168.0.0/16
        octets[0] == 100 && octets[1] in 64..127 -> true // 100.64.0.0/10 (CGNAT)
        octets[0] == 169 && octets[1] == 254 -> true // 169.254.0.0/16 (link-local)
        else -> false
    }
}
