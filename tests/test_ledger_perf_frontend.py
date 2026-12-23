"""Bundle C (#69): ledger frontend perf behavior in Chromium.

Same harness shape as tests/test_ledger_lazy_behavior.py: the real page is
served through Playwright routes with every /api/* response controlled by
the test, so these tests mock the locked Shared Contracts payloads
(view=summary, per-ticker detail, include_names) instead of depending on
Bundle A / Bundle B landing first.
"""

import json
import mimetypes
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit, parse_qs

ROOT = Path(__file__).resolve().parents[1]
SYSTEM_PYTHON = Path("/usr/bin/python3")

SCENARIOS = [
    "summary_params_render_sort_quicksell_bulk",
    "lazy_detail_expand_error_and_races",
    "legacy_array_compat_and_invalid",
    "closed_sales_lazy_names",
    "closed_sales_expand_while_in_flight",
    "snapshot_first_paint",
    "snapshot_failure_privacy_and_eye",
    "snapshot_persist_orders_mutation_boundaries",
    "empty_cache_loading_message",
]


if __name__ != "__main__":
    import pytest

    @pytest.mark.parametrize("scenario", SCENARIOS)
    def test_ledger_perf_frontend(client, tmp_path, scenario):
        probe = subprocess.run(
            [str(SYSTEM_PYTHON), "-c", "import playwright.sync_api"],
            capture_output=True, text=True,
        ) if SYSTEM_PYTHON.exists() else None
        if probe is None or probe.returncode:
            pytest.skip("system Python has no Playwright installation")
        html_text = re.sub(
            r'<script id="initial-portfolios"[^>]*>.*?</script>',
            "",
            client.get("/ledger").get_data(as_text=True),
            flags=re.DOTALL,
        )
        m = re.search(r'data-user-id="([^"]+)"', html_text)
        user_id = m.group(1) if m else "1"
        page_html = tmp_path / "ledger.html"
        page_html.write_text(html_text)
        result = subprocess.run(
            [str(SYSTEM_PYTHON), str(Path(__file__).resolve()),
             scenario, str(page_html), user_id],
            cwd=ROOT, capture_output=True, text=True, timeout=90,
        )
        assert result.returncode == 0, result.stdout + result.stderr


FETCH_STUB = r"""(() => {
    const pending = [];
    window.ledgerTestRequests = pending;
    window.fetch = (input, options = {}) => {
        const url = new URL(String(input), location.href);
        const method = options.method || 'GET';
        if (url.pathname === '/api/portfolios') {
            return Promise.resolve(new Response(JSON.stringify([
                {id: 1, name: 'First'}, {id: 2, name: 'Second'}
            ]), {status: 200, headers: {'Content-Type': 'application/json'}}));
        }
        if (url.pathname.startsWith('/api/transactions') ||
                url.pathname === '/api/portfolio/realized') {
            return new Promise((resolve, reject) => {
                pending.push({url: url.href, path: url.pathname, method,
                              body: options.body || null, resolve, reject});
            });
        }
        return Promise.resolve(new Response('{}', {status: 200,
            headers: {'Content-Type': 'application/json'}}));
    };
    window.answerLedgerRequest = (index, body, status = 200) => {
        const request = pending[index];
        if (!request) throw new Error(`Missing request ${index}`);
        request.resolve(new Response(status === 204 ? null : JSON.stringify(body), {
            status, headers: {'Content-Type': 'application/json'}
        }));
    };
    window.rejectLedgerRequest = (index) => pending[index].reject(new Error('offline'));
})();"""


def tx(ident, ticker="AAPL", *, qty=1, kind="BUY", currency="USD",
       price=210.0, quoted=True, date="2026-01-02"):
    row = {
        "id": ident, "ticker": ticker, "transaction_date": date,
        "transaction_type": kind, "qty": qty, "price": price,
        "currency": currency, "display_currency": "CAD",
        "price_display": price * 1.37, "fee": 0.5,
        "group_avg_cost": 200.0,
    }
    if quoted:
        row.update({
            "price_now": 210.5, "value": qty * 210.5 * 1.37,
            "total_gain": qty * 10.5, "total_gain_pct": 15.3,
            "group_value": 2883.85, "group_total_gain": 382.65,
            "group_total_gain_pct": 15.3, "group_day_gain": 12.4,
            "group_day_gain_pct": 0.43,
        })
    return row


def group(ticker="AAPL", *, tx_count=5, net_qty=10.0, quoted=True,
          price_now=210.5, value=2883.85):
    if quoted:
        return {
            "ticker": ticker, "tx_count": tx_count, "net_qty": net_qty,
            "currency": "USD", "display_currency": "CAD",
            "avg_cost": 250.12, "quoted": True, "price_now": price_now,
            "value": value, "cost_basis": 2501.2, "total_gain": 382.65,
            "total_gain_pct": 15.3, "day_gain": 12.4, "day_gain_pct": 0.43,
        }
    return {
        "ticker": ticker, "tx_count": tx_count, "net_qty": net_qty,
        "currency": "USD", "display_currency": "CAD",
        "avg_cost": 250.12, "quoted": False, "price_now": None,
        "value": None, "cost_basis": None, "total_gain": None,
        "total_gain_pct": None, "day_gain": None, "day_gain_pct": None,
    }


def summary_payload(groups, total=42, latest="2026-03-16"):
    return {"currency": "CAD", "latest_buy_date": latest,
            "total_transactions": total, "groups": groups}


def sale(ticker="AAPL", *, name="Apple Inc", realized=40.0):
    return {
        "ticker": ticker, "name": name, "transaction_date": "2026-01-02",
        "qty": 1, "avg_cost": 10.0, "price": 14.0, "currency": "USD",
        "realized": realized, "realized_pct": 40.0, "degraded": None,
    }


def indices(page, path, method="GET"):
    return page.evaluate("""([p, m]) => window.ledgerTestRequests
        .map((r, i) => ({...r, i})).filter(r => r.path === p && r.method === m)
        .map(r => r.i)""", [path, method])


def wait_req(page, path, count=1, method="GET"):
    page.wait_for_function("""([p, c, m]) =>
        window.ledgerTestRequests.filter(r => r.path === p && r.method === m).length >= c
        """, arg=[path, count, method])
    return indices(page, path, method)[count - 1]


def url_of(page, idx):
    return page.evaluate("i => ledgerTestRequests[i].url", idx)


def params_of(page, idx):
    return {k: v[0] for k, v in parse_qs(urlsplit(url_of(page, idx)).query).items()}


def answer(page, idx, body, status=200):
    page.evaluate("([i, b, s]) => answerLedgerRequest(i, b, s)", [idx, body, status])


def reject(page, idx):
    page.evaluate("i => rejectLedgerRequest(i)", idx)


def flush(page):
    page.evaluate("async () => { await new Promise(requestAnimationFrame);"
                  " await new Promise(requestAnimationFrame); }")


def boot_summary(page, groups=None, total=42, latest="2026-03-16", sales=None):
    page.goto("http://ledger.test/ledger", wait_until="load")
    ledger = wait_req(page, "/api/transactions")
    realized = wait_req(page, "/api/portfolio/realized")
    answer(page, ledger, summary_payload(
        groups if groups is not None else [group()], total, latest))
    answer(page, realized, sales or {"rows": [], "total_realized": 0,
                                     "names_included": False})
    page.wait_for_function("document.querySelector('#ledger-body').children.length > 0")
    page.wait_for_function("document.querySelector('#realized-total').textContent.length > 0")
    return ledger, realized


def click_group(page, ticker):
    page.locator(f'.ledger-group[data-ticker="{ticker}"] td[data-col="date"]').click()


def detail_ids(page):
    return page.locator("#ledger-body .tx-detail[data-id]").evaluate_all(
        "rows => rows.map(r => Number(r.dataset.id))")


def snapshot_key(page):
    return page.evaluate("""() => {
        for (let i = 0; i < localStorage.length; i++) {
            const k = localStorage.key(i);
            if (k && k.startsWith('portfoliarr_ledger_v1:')) return k;
        } return null; }""")


def read_snapshot(page, user="__USER__"):
    return page.evaluate("""(u) => {
        const raw = localStorage.getItem(`portfoliarr_ledger_v1:${u}:1`);
        return raw ? JSON.parse(raw) : null; }""", user)


# ---------------------------------------------------------------- scenarios

def summary_params_render_sort_quicksell_bulk(page, user):
    ledger, realized = boot_summary(page, groups=[
        group("ZZZ", net_qty=2.0, value=100.0),
        group("AAPL"),
        group("NOPE", quoted=False),
    ], total=9)
    p = params_of(page, ledger)
    assert p.get("view") == "summary", p
    assert p.get("include_closed") == "0", p  # default pref hides closed
    assert params_of(page, realized).get("include_names") == "0", p
    assert url_of(page, realized).find("include_names=0") != -1
    assert page.locator(".ledger-group").count() == 3
    assert page.locator('#ledger-latest-buy-date').inner_text() == "2026-03-16"
    # Unquoted group: facts paint, live cells dash.
    nope = page.locator('.ledger-group[data-ticker="NOPE"]')
    assert "—" in nope.locator('td[data-col="value"]').inner_text()
    assert nope.locator(".ticker-sell-btn").count() == 0
    # Sorting by ticker works on summary groups.
    page.locator('.ledger-table th[data-col="ticker"]').dispatch_event("click")
    order = page.locator(".ledger-group").evaluate_all("r => r.map(x => x.dataset.ticker)")
    assert order == ["AAPL", "NOPE", "ZZZ"], order
    # Privacy eye masks group numbers but keeps percentages.
    page.locator("#hide-ledger-toggle").click()
    aapl = page.locator('.ledger-group[data-ticker="AAPL"]')
    assert aapl.locator('td[data-col="qty"]').inner_text() == "****"
    assert "%" in aapl.locator('td[data-col="total_gain_pct"]').inner_text()
    page.locator("#hide-ledger-toggle").click()
    # Quick Sell reads net_qty / price_now off the summary group (no expansion).
    aapl.locator(".ticker-sell-btn").dispatch_event("click")
    assert page.locator('#tx-form [name="ticker"]').input_value() == "AAPL"
    assert page.locator('#tx-form [name="qty"]').input_value() == "10"
    assert page.locator('#tx-form [name="price"]').input_value() == "210.50"
    assert page.locator('#tx-form [name="type"]').input_value() == "SELL"
    assert indices(page, "/api/transactions", "POST") == []
    # Bulk delete confirmation count comes from tx_count.
    page.evaluate("() => { window.__promptMsg = null;"
                  " showPrompt = async (o) => { window.__promptMsg = o.message; return 'AAPL'; }; }")
    aapl.locator(".ticker-delete-btn").dispatch_event("click")
    bulk = wait_req(page, "/api/transactions/ticker/AAPL", method="DELETE")
    assert "5" in page.evaluate("window.__promptMsg")
    assert indices(page, "/api/transactions/ticker/%5EGSPC") == []
    answer(page, bulk, None, 204)
    # The mutation refresh (ledger+realized) lands first.
    ml = wait_req(page, "/api/transactions", 2)
    mr = wait_req(page, "/api/portfolio/realized", 2)
    answer(page, ml, summary_payload([group("AAPL")], total=5))
    answer(page, mr, {"rows": [], "total_realized": 0, "names_included": False})
    page.wait_for_function("document.querySelectorAll('.ledger-group').length === 1")
    # showClosedPositions=true flips include_closed on the next fetch.
    page.evaluate("() => { localStorage.setItem('showClosedPositions', 'true'); refreshLedger(); }")
    nxt = wait_req(page, "/api/transactions", 3)
    assert params_of(page, nxt).get("include_closed") == "1"
    answer(page, nxt, summary_payload([group("AAPL"), group("OLD", net_qty=0.0)], total=6))
    page.wait_for_function("document.querySelector('[data-ticker=\"OLD\"]')")
    # Only-closed portfolio with include_closed=0 -> honest message.
    page.evaluate("() => { localStorage.setItem('showClosedPositions', 'false'); refreshLedger(); }")
    nxt2 = wait_req(page, "/api/transactions", 4)
    answer(page, nxt2, summary_payload([], total=6))
    page.wait_for_function("document.querySelector('#ledger-body').textContent.includes('No open positions')")


def lazy_detail_expand_error_and_races(page, user):
    ledger, _ = boot_summary(page, groups=[
        group("^GSPC", net_qty=3.0), group("AAPL"), group("MSFT")], total=7)
    # Expand: loading placeholder, one encoded ticker fetch.
    click_group(page, "^GSPC")
    page.wait_for_function("document.querySelector('#ledger-body').textContent.includes('Loading transactions...')")
    t1 = wait_req(page, "/api/transactions/ticker/%5EGSPC")
    assert "%5EGSPC" in url_of(page, t1)
    assert params_of(page, t1).get("currency") == "CAD"
    answer(page, t1, [tx(11, "^GSPC"), tx(10, "^GSPC", kind="SELL")])
    page.wait_for_function("document.querySelectorAll('.tx-detail[data-id]').length === 2")
    assert detail_ids(page) == [11, 10]
    # Collapse + re-expand: cached, no new fetch.
    click_group(page, "^GSPC")
    click_group(page, "^GSPC")
    assert detail_ids(page) == [11, 10]
    assert len(indices(page, "/api/transactions/ticker/%5EGSPC")) == 1
    # Edit lookup works from lazily fetched details.
    page.locator('.tx-detail[data-id="11"] .edit').dispatch_event("click")
    assert page.locator('#tx-form [name="ticker"]').is_disabled()
    page.evaluate("exitEditMode()")
    # Error row for a failed group; other group unaffected.
    click_group(page, "AAPL")
    t2 = wait_req(page, "/api/transactions/ticker/AAPL")
    reject(page, t2)
    page.wait_for_function("document.querySelector('#ledger-body').textContent.includes('Could not load transactions')")
    assert detail_ids(page) == [11, 10]
    click_group(page, "AAPL")  # collapse
    click_group(page, "AAPL")  # re-expand retries
    t3 = wait_req(page, "/api/transactions/ticker/AAPL", 2)
    answer(page, t3, [tx(20, "AAPL")])
    page.wait_for_function("document.querySelector('.tx-detail[data-id=\"20\"]')")
    # Collapse before reply discards the late response.
    click_group(page, "MSFT")
    t4 = wait_req(page, "/api/transactions/ticker/MSFT")
    click_group(page, "MSFT")
    answer(page, t4, [tx(30, "MSFT")])
    flush(page)
    assert 30 not in detail_ids(page)
    # Currency switch discards an in-flight detail reply.
    click_group(page, "MSFT")
    t5a = wait_req(page, "/api/transactions/ticker/MSFT", 2)
    page.locator("#usd-native-toggle").check()
    cad = wait_req(page, "/api/transactions", 2)
    answer(page, cad, summary_payload([group("MSFT")], total=1))
    page.wait_for_function("document.querySelector('[data-ticker=\"MSFT\"]')")
    answer(page, t5a, [tx(31, "MSFT")])
    t5 = wait_req(page, "/api/transactions/ticker/MSFT", 3)
    flush(page)
    assert 31 not in detail_ids(page)
    answer(page, t5, [tx(32, "MSFT")])
    page.wait_for_function("document.querySelector('.tx-detail[data-id=\"32\"]')")
    # Auto-refresh of an expanded group: poll refetch replaces its details
    # via a fresh ticker fetch.
    page.evaluate("() => { refreshLedger(); }")
    nxt = wait_req(page, "/api/transactions", 3)
    answer(page, nxt, summary_payload([group("MSFT")], total=1))
    t6 = wait_req(page, "/api/transactions/ticker/MSFT", 4)
    answer(page, t6, [tx(33, "MSFT")])
    page.wait_for_function("document.querySelector('.tx-detail[data-id=\"33\"]')")
    assert 32 not in detail_ids(page)


def legacy_array_compat_and_invalid(page, user):
    page.goto("http://ledger.test/ledger", wait_until="load")
    ledger = wait_req(page, "/api/transactions")
    realized = wait_req(page, "/api/portfolio/realized")
    rows = [tx(2, qty=2), tx(1, qty=3), tx(3, "ZZZ")]
    answer(page, ledger, rows)
    answer(page, realized, {"rows": [], "total_realized": 0})  # legacy: no names_included
    page.wait_for_function("document.querySelector('[data-ticker=\"BRK.B\"], [data-ticker=\"AAPL\"]')")
    # Legacy payloads use AAPL ticker from tx(); expand makes zero ticker fetches.
    click_group(page, "AAPL")
    assert detail_ids(page) == [2, 1]
    flush(page)
    assert [i for i in indices(page, "/api/transactions/ticker/AAPL")] == []
    # No names_included (legacy) -> expanding closed sales does not upgrade-fetch.
    page.locator("#closed-sales-toggle").click()
    flush(page)
    assert len(indices(page, "/api/portfolio/realized")) == 1
    page.locator("#closed-sales-toggle").click()
    # Malformed object payload is an invalid-ledger failure (rows stay, dashed).
    page.evaluate("() => { refreshLedger(); }")
    bad = wait_req(page, "/api/transactions", 2)
    answer(page, bad, {"bad": "payload"})
    page.wait_for_function("!document.querySelector('.ticker-sell-btn')")
    assert page.locator(".ledger-group").count() == 2
    assert page.locator('.ledger-group td[data-col="value"]').first.inner_text() == "—"


def closed_sales_lazy_names(page, user):
    ledger, realized = boot_summary(
        page, sales={"rows": [sale(name=None)], "total_realized": 40,
                     "names_included": False})
    assert params_of(page, realized).get("include_names") == "0"
    assert "40.00" in page.locator("#realized-total").inner_text()
    # Expand AFTER reply: rows render immediately (name dash), one bg upgrade.
    page.locator("#closed-sales-toggle").click()
    assert page.locator(".closed-sales-row").count() == 1
    assert page.locator('td[data-cs-col="name"]').inner_text() == "—"
    up = wait_req(page, "/api/portfolio/realized", 2)
    assert params_of(page, up).get("include_names") == "1"
    assert page.locator(".closed-sales-row").count() == 1, "upgrade wiped rows"
    answer(page, up, {"rows": [sale(name="Apple Inc")], "total_realized": 40,
                      "names_included": True})
    page.wait_for_function("document.querySelector('td[data-cs-col=\"name\"]').textContent === 'Apple Inc'")
    # Collapsing discards a stale upgrade reply.
    page.locator("#closed-sales-toggle").click()
    page.evaluate("() => { refreshClosedSales(); }")
    r3 = wait_req(page, "/api/portfolio/realized", 3)
    assert params_of(page, r3).get("include_names") == "0"
    answer(page, r3, {"rows": [sale(name=None)], "total_realized": 40,
                      "names_included": False})
    flush(page)
    page.locator("#closed-sales-toggle").click()
    up2 = wait_req(page, "/api/portfolio/realized", 4)
    page.locator("#closed-sales-toggle").click()  # collapse before reply
    page.evaluate("() => { /* portfolio switch discards too */"
                  " document.querySelector('#portfolio-select').value = '2';"
                  " document.querySelector('#portfolio-select').dispatchEvent(new Event('change', {bubbles: true})); }")
    flush(page)
    answer(page, up2, {"rows": [sale("ZZZ", name="Zed")], "total_realized": 99,
                       "names_included": True})
    l2 = wait_req(page, "/api/transactions", 2)
    s2 = wait_req(page, "/api/portfolio/realized", 5)
    answer(page, l2, summary_payload([group("MSFT")], total=1))
    answer(page, s2, {"rows": [sale("MSFT", name=None)], "total_realized": 7,
                      "names_included": False})
    flush(page)
    assert "99" not in page.locator("#realized-total").inner_text()
    assert page.locator(".closed-sales-row").count() == 0


def closed_sales_expand_while_in_flight(page, user):
    page.goto("http://ledger.test/ledger", wait_until="load")
    ledger = wait_req(page, "/api/transactions")
    realized = wait_req(page, "/api/portfolio/realized")
    answer(page, ledger, summary_payload([group()], total=1))
    flush(page)
    # Expand while the collapsed include_names=0 fetch is still in flight.
    page.locator("#closed-sales-toggle").click()
    assert "Loading" in page.locator("#closed-sales-body").inner_text()
    answer(page, realized, {"rows": [sale(name=None)], "total_realized": 40,
                            "names_included": False})
    # Reply lands open: rows visible immediately + single bg upgrade.
    page.wait_for_function("document.querySelectorAll('.closed-sales-row').length === 1")
    up = wait_req(page, "/api/portfolio/realized", 2)
    assert params_of(page, up).get("include_names") == "1"
    assert page.locator(".closed-sales-row").count() == 1
    answer(page, up, {"rows": [sale(name="Apple Inc")], "total_realized": 40,
                      "names_included": True})
    page.wait_for_function("document.querySelector('td[data-cs-col=\"name\"]').textContent === 'Apple Inc'")
    assert len(indices(page, "/api/portfolio/realized")) == 2


def _seed(page, user, *, hide=False, include_closed=False, groups=None,
          total_realized=123.45, has_realized=True, mutate=None):
    snap = {
        "v": 1, "currency": "CAD", "include_closed": include_closed,
        "latest_buy_date": "2026-02-02", "total_transactions": 42,
        "groups": groups if groups is not None else [group("CACHED", value=1111.11)],
        "total_realized": total_realized, "has_realized": has_realized,
    }
    if mutate:
        mutate(snap)
    payload = json.dumps(snap)
    if "ledger.test" not in page.url:
        page.goto("http://ledger.test/ledger", wait_until="load")
    page.evaluate("""([u, p, hide]) => {
        localStorage.setItem(`portfoliarr_ledger_v1:${u}:1`, p);
        localStorage.setItem('hideLedger', hide ? 'true' : 'false');
        localStorage.setItem('showClosedPositions', 'false');
    }""", [user, payload, hide])
    return payload


def snapshot_first_paint(page, user):
    _seed(page, user)
    page.goto("http://ledger.test/ledger", wait_until="load")
    ledger = wait_req(page, "/api/transactions")
    # Cached numbers paint immediately, muted -- NOT dashes.
    page.wait_for_function("document.querySelector('[data-ticker=\"CACHED\"]')")
    cached = page.locator('.ledger-group[data-ticker="CACHED"]')
    assert "1,111.11" in cached.locator('td[data-col="value"]').inner_text()
    assert page.locator(".ledger-card").evaluate(
        "el => el.classList.contains('portfolio-stale') && el.getAttribute('aria-busy') === 'true'")
    assert page.locator(".closed-sales-total").evaluate(
        "el => el.classList.contains('portfolio-stale') && el.getAttribute('aria-busy') === 'true'")
    assert "123.45" in page.locator("#realized-total").inner_text()
    assert page.locator('#ledger-latest-buy-date').inner_text() == "2026-02-02"
    # Mutating group actions suppressed while pending.
    assert cached.locator(".ticker-sell-btn").count() == 0
    assert cached.locator(".ticker-delete-btn").count() == 0
    # No premature perf marks.
    marks = page.evaluate("() => (window.PortfoliarrPerf && PortfoliarrPerf.summary) ? PortfoliarrPerf.summary().marks : {}")
    assert "ledger:rows" not in marks, marks
    assert "ledger:closed" not in marks, marks
    realized = wait_req(page, "/api/portfolio/realized")
    # Live ledger settles: stale cleared on card, actions enabled, mark fired.
    answer(page, ledger, summary_payload([group("LIVE")], total=3, latest="2026-03-01"))
    page.wait_for_function("document.querySelector('[data-ticker=\"LIVE\"]')")
    assert not page.locator(".ledger-card").evaluate(
        "el => el.classList.contains('portfolio-stale') || el.hasAttribute('aria-busy')")
    assert page.locator('.ledger-group[data-ticker="LIVE"] .ticker-sell-btn').count() == 1
    marks = page.evaluate("() => PortfoliarrPerf.summary().marks")
    assert "ledger:rows" in marks
    # Realized settles: stale cleared on the closed-sales total (nit 1).
    assert page.locator(".closed-sales-total").evaluate(
        "el => el.classList.contains('portfolio-stale')")
    answer(page, realized, {"rows": [], "total_realized": 55, "names_included": False})
    page.wait_for_function("!document.querySelector('.closed-sales-total').classList.contains('portfolio-stale')")
    assert not page.locator(".closed-sales-total").evaluate("el => el.hasAttribute('aria-busy')")
    assert "55.00" in page.locator("#realized-total").inner_text()


def snapshot_failure_privacy_and_eye(page, user):
    _seed(page, user)
    page.goto("http://ledger.test/ledger", wait_until="load")
    ledger = wait_req(page, "/api/transactions")
    page.wait_for_function("document.querySelector('[data-ticker=\"CACHED\"]')")
    # Eye works during the stale paint, keeping pending suppression.
    page.locator("#hide-ledger-toggle").click()
    cached = page.locator('.ledger-group[data-ticker="CACHED"]')
    assert cached.locator('td[data-col="qty"]').inner_text() == "****"
    assert cached.locator(".ticker-sell-btn").count() == 0
    page.locator("#hide-ledger-toggle").click()
    assert "1,111.11" in cached.locator('td[data-col="value"]').inner_text()
    # Live failure: cached numbers become dashes, stale styling cleared.
    reject(page, ledger)
    page.wait_for_function("!document.querySelector('.ledger-card').classList.contains('portfolio-stale')")
    assert page.locator('.ledger-group[data-ticker="CACHED"] td[data-col="value"]').inner_text() == "—"
    assert not page.locator(".ledger-card").evaluate("el => el.hasAttribute('aria-busy')")
    # Realized failure also clears its stale total (nit 1, failure path).
    realized = wait_req(page, "/api/portfolio/realized")
    reject(page, realized)
    page.wait_for_function("!document.querySelector('.closed-sales-total').classList.contains('portfolio-stale')")

    # Privacy masked at boot: snapshot neither read nor written.
    seeded = _seed(page, user, hide=True)
    page.goto("http://ledger.test/ledger", wait_until="load")
    ledger2 = wait_req(page, "/api/transactions")
    page.wait_for_function("document.querySelector('#ledger-body').textContent.includes('Loading ledger...')")
    assert page.locator('[data-ticker="CACHED"]').count() == 0
    realized2 = wait_req(page, "/api/portfolio/realized")
    answer(page, ledger2, summary_payload([group("LIVEH")], total=1))
    answer(page, realized2, {"rows": [], "total_realized": 9, "names_included": False})
    page.wait_for_function("document.querySelector('[data-ticker=\"LIVEH\"]')")
    flush(page)
    assert page.evaluate("([u]) => localStorage.getItem(`portfoliarr_ledger_v1:${u}:1`)", [user]) == seeded

    # Corrupt / mismatched snapshots are ignored safely.
    _seed(page, user, hide=False)
    page.evaluate("([u]) => localStorage.setItem(`portfoliarr_ledger_v1:${u}:1`, '{oops')", [user])
    page.goto("http://ledger.test/ledger", wait_until="load")
    assert page.locator('[data-ticker="CACHED"]').count() == 0
    _seed(page, user, hide=False, include_closed=True)  # pref is false -> mismatch
    page.goto("http://ledger.test/ledger", wait_until="load")
    wait_req(page, "/api/transactions")
    assert page.locator('[data-ticker="CACHED"]').count() == 0


def snapshot_persist_orders_mutation_boundaries(page, user):
    # Order 1: ledger settles before realized -> snapshot gains realized later.
    page.goto("http://ledger.test/ledger", wait_until="load")
    ledger = wait_req(page, "/api/transactions")
    realized = wait_req(page, "/api/portfolio/realized")
    answer(page, ledger, summary_payload([group("LIVE")], total=3))
    page.wait_for_function("document.querySelector('[data-ticker=\"LIVE\"]')")
    snap = read_snapshot(page, user)
    assert snap and snap["groups"][0]["ticker"] == "LIVE" and snap["has_realized"] is False
    answer(page, realized, {"rows": [], "total_realized": None, "names_included": False})
    page.wait_for_function("document.querySelector('#realized-total')")
    flush(page)
    snap = read_snapshot(page, user)
    assert snap["has_realized"] is True and snap["total_realized"] is None, snap
    # Mutation (log) invalidates BEFORE refetch, clearing BOTH trackers.
    page.evaluate("() => { txForm.elements.ticker.value = 'AAPL';"
                  " txForm.elements.date.value = '2026-01-02';"
                  " txForm.elements.price.value = '10';"
                  " txForm.elements.qty.value = '1';"
                  " txForm.elements.type.value = 'BUY'; }")
    page.locator("#tx-form").dispatch_event("submit")
    post = wait_req(page, "/api/transactions", method="POST")
    answer(page, post, {"id": 99, "warnings": []}, 201)
    l2 = wait_req(page, "/api/transactions", 2)
    s2 = wait_req(page, "/api/portfolio/realized", 2)
    assert read_snapshot(page, user) is None, "mutation must drop the snapshot"
    # Fast ledger reply must not re-save the pre-mutation realized total.
    answer(page, l2, summary_payload([group("LIVE2")], total=4))
    page.wait_for_function("document.querySelector('[data-ticker=\"LIVE2\"]')")
    snap = read_snapshot(page, user)
    assert snap and snap["has_realized"] is False, snap
    answer(page, s2, {"rows": [], "total_realized": 77, "names_included": False})
    flush(page)
    snap = read_snapshot(page, user)
    assert snap["total_realized"] == 77 and snap["has_realized"] is True

    # Order 2 (fresh storage): realized settles first, ledger second.
    page.evaluate("() => localStorage.clear()")
    page.goto("http://ledger.test/ledger", wait_until="load")
    # Reloading re-runs the fetch stub, so request counts restart at 1.
    ledger3 = wait_req(page, "/api/transactions", 1)
    realized3 = wait_req(page, "/api/portfolio/realized", 1)
    answer(page, realized3, {"rows": [], "total_realized": 31, "names_included": False})
    flush(page)
    assert read_snapshot(page, user) is None, "no ledger data to save yet"
    answer(page, ledger3, summary_payload([group("ORD2")], total=2))
    page.wait_for_function("document.querySelector('[data-ticker=\"ORD2\"]')")
    snap = read_snapshot(page, user)
    assert snap and snap["total_realized"] == 31 and snap["has_realized"] is True, snap

    # >200 groups: never write a truncated snapshot; a prior one is removed.
    many = [group(f"T{i:03d}") for i in range(201)]
    page.evaluate("() => { refreshLedger(); }")
    l4 = wait_req(page, "/api/transactions", 2)
    answer(page, l4, summary_payload(many, total=201))
    page.wait_for_function("document.querySelectorAll('.ledger-group').length === 201")
    assert read_snapshot(page, user) is None


def empty_cache_loading_message(page, user):
    page.goto("http://ledger.test/ledger", wait_until="load")
    page.wait_for_function("document.querySelector('#ledger-body').textContent.includes('Loading ledger...')")
    ledger = wait_req(page, "/api/transactions")
    realized = wait_req(page, "/api/portfolio/realized")
    answer(page, ledger, summary_payload([], total=0, latest=None))
    answer(page, realized, {"rows": [], "total_realized": 0, "names_included": False})
    page.wait_for_function("document.querySelector('#ledger-body').textContent.includes('No transactions yet')")
    assert page.locator('#ledger-latest-buy-date').inner_text() == "—"


def main():
    from playwright.sync_api import sync_playwright

    scenario, html_path, user = sys.argv[1], sys.argv[2], sys.argv[3]
    html = Path(html_path).read_text()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        context.add_init_script(FETCH_STUB)

        def route_request(route):
            url = urlsplit(route.request.url)
            if url.netloc == "ledger.test" and url.path == "/ledger":
                route.fulfill(status=200, content_type="text/html", body=html)
            elif url.netloc == "ledger.test" and url.path.startswith("/static/"):
                path = ROOT / url.path.lstrip("/")
                if path.is_file():
                    ct = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                    route.fulfill(status=200, content_type=ct, body=path.read_bytes())
                else:
                    route.fulfill(status=404, body="")
            else:
                route.fulfill(status=200, content_type="text/css", body="")

        context.route("**/*", route_request)
        page = context.new_page()
        page.set_default_timeout(8000)
        page.set_default_navigation_timeout(10000)
        errors, console_errors = [], []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: console_errors.append(m.text)
                if m.type == "error" else None)
        try:
            globals()[scenario](page, user)
        except Exception:
            try:
                print("DEBUG body:", page.locator("#ledger-body").inner_text()[:500])
                print("DEBUG errors:", errors, console_errors)
                print("DEBUG reqs:", page.evaluate("() => (window.ledgerTestRequests||[]).map(r => r.method + ' ' + r.url)"))
            except Exception as exc:
                print("DEBUG failed:", exc)
            raise
        try:
            assert not errors, f"Unexpected browser errors: {errors}"
            allowed = ("ledger refresh failed:", "closed sales refresh failed:",
                       "ledger detail refresh failed:")
            unexpected = [e for e in console_errors
                          if not e.startswith(allowed)]
            assert not unexpected, f"Unexpected console errors: {unexpected}"
        finally:
            browser.close()


import sys  # noqa: E402  (main() uses it; kept with the harness like the sibling suite)

if __name__ == "__main__":
    main()
