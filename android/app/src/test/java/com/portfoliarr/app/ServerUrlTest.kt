package com.portfoliarr.app

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * JVM tests for the pure server/page URL policy (ServerUrl). The server
 * rule is the strict one: a typed server address must be https anywhere,
 * or http only on a private/local host, with no userinfo, query or fragment.
 * The page rule is the grandfathered WebView rule: http(s) pages keep
 * loading (query/fragment/subpath and all), javascript: never does.
 */
class ServerUrlTest {

    private fun server(vararg urls: String?) {
        for (url in urls) {
            assertTrue("server must allow: $url", ServerUrl.isAllowedServerUrl(url))
        }
    }

    private fun serverReject(vararg urls: String?) {
        for (url in urls) {
            assertFalse("server must reject: $url", ServerUrl.isAllowedServerUrl(url))
        }
    }

    private fun page(vararg urls: String?) {
        for (url in urls) {
            assertTrue("page must allow: $url", ServerUrl.isAllowedPageUrl(url))
        }
    }

    private fun pageReject(vararg urls: String?) {
        for (url in urls) {
            assertFalse("page must reject: $url", ServerUrl.isAllowedPageUrl(url))
        }
    }

    // ── server: allowed ────────────────────────────────────────────────

    @Test
    fun serverAllowsHttpsAnywhere() {
        server(
            "https://example.com",
            "https://example.com:8443",
            "https://8.8.8.8",
            "https://192.168.1.10:9967",
        )
    }

    @Test
    fun serverAllowsHttpOnPrivateIpv4() {
        server(
            "http://192.168.1.10",
            "http://192.168.1.10:9967",
            "http://10.0.0.5",
            "http://172.16.0.1",
            "http://172.31.255.255",
            "http://127.0.0.1:9967",
            "http://100.64.0.1",
            "http://100.127.255.255",
            "http://169.254.1.1",
        )
    }

    @Test
    fun serverAllowsHttpOnPrivateIpv6() {
        server(
            "http://[::1]:9967",
            "http://[fc00::1]",
            "http://[fd12::1]",
            "http://[fe80::1]",
        )
    }

    @Test
    fun serverAllowsHttpOnLocalNames() {
        server(
            "http://nas:9967",
            "http://nas.local:9967",
            "http://x.home.arpa",
            "http://x.lan",
            "http://x.internal",
            "http://localhost:9967",
        )
    }

    @Test
    fun serverAllowsSubpathAndTrailingSlash() {
        server(
            "https://example.com/portfoliarr",
            "https://example.com/",
            "http://192.168.1.10:9967/",
            "http://192.168.1.10:9967/portfoliarr/",
        )
    }

    // ── server: rejected ───────────────────────────────────────────────

    @Test
    fun serverRejectsHttpOutsideThePrivateRanges() {
        serverReject(
            "http://172.15.0.1",
            "http://172.32.0.1",
            "http://100.63.0.1",
            "http://100.128.0.1",
            "http://8.8.8.8",
            "http://8.8.8.8:9967",
            "http://example.com",
            "http://localhost.evil.com",
            "http://[2606:4700::1]",
        )
    }

    @Test
    fun serverRejectsUserinfoQueryAndFragment() {
        serverReject(
            "https://user@example.com",
            "https://user:pass@example.com",
            "http://user@192.168.1.10:9967",
            "https://example.com/?next=/ledger",
            "http://192.168.1.10:9967?next=/ledger",
            "https://example.com/#top",
            "http://nas.local/#top",
        )
    }

    @Test
    fun serverRejectsBlankNullAndForeignSchemes() {
        serverReject(
            null,
            "",
            "   ",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "ftp://192.168.1.10",
            "192.168.1.10:9967",
            "example.com",
            "https://",
        )
    }

    @Test
    fun serverRejectsSpacesAndNonCanonicalHosts() {
        serverReject(
            "http://192. 168.1.10",
            "http://exa mple.com:9967",
            "http://0177.0.0.1",
            "http://0x7f000001",
            "http://192.168.1",
        )
    }

    // ── page: grandfathered WebView semantics ──────────────────────────

    @Test
    fun pageAllowsPublicHttpAndFullUrlShapes() {
        page(
            "http://example.com",
            "http://example.com/ledger?tab=all#top",
            "http://8.8.8.8/",
            "https://example.com/ledger?next=%2Fauth%2Flogin",
            "http://192.168.1.10:9967/auth/login?next=%2Fledger",
        )
    }

    @Test
    fun pageRejectsUserinfoAndNonHttpUrls() {
        pageReject(
            "https://user@example.com/ledger",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "data:text/html,hi",
            null,
            "",
        )
    }

    // ── isPrivateOrLocalHost, directly ─────────────────────────────────

    @Test
    fun privateOrLocalHostAcceptsPrivateAndLocalHosts() {
        for (host in listOf(
            "192.168.1.10", "10.0.0.5", "172.16.0.1", "172.31.255.255",
            "127.0.0.1", "100.64.0.1", "100.127.255.255", "169.254.1.1",
            "::1", "fc00::1", "fd12::1", "fe80::1",
            "localhost", "nas", "nas.local", "x.home.arpa", "x.lan",
            "x.internal", "nas_box", "NAS.LOCAL",
        )) {
            assertTrue("must be private/local: $host", ServerUrl.isPrivateOrLocalHost(host))
        }
    }

    @Test
    fun privateOrLocalHostRejectsPublicAndLookalikeHosts() {
        for (host in listOf(
            "8.8.8.8", "example.com", "172.15.0.1", "172.32.0.1",
            "100.63.0.1", "100.128.0.1", "2606:4700::1",
            "localhost.evil.com", "evil-local.com", "0177.0.0.1", "192.168.1", "",
        )) {
            assertFalse(
                "must not be private/local: $host",
                ServerUrl.isPrivateOrLocalHost(host),
            )
        }
    }
}
