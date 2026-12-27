# tests/test_android_watchlist_widget.py
# =======================================
# Contract pins for the Android watchlist widget (roadmap #59).
#
# pytest cannot compile Kotlin, so these are source/meta-tests in the same
# spirit as test_android_widget.py: they lock the pieces of the
# Kotlin/manifest/resource wiring the feature depends on. Runtime behaviour
# is the on-device GUI gate's job; the pure formatter has real JVM tests in
# CI (WatchlistFormatTest).
#
# What matters here, and why:
#   * the read path presents ONLY the scoped bearer token — never the
#     session cookie or the secret store;
#   * the bearer route is /api/widget/watchlist and nothing else;
#   * the connect screen is the only place the saved session appears, it
#     mints a watchlist-scoped token, returns the launcher's appWidgetId,
#     and never logs the session or the token;
#   * the widget is a RemoteViews collection (ListView), so its service is
#     declared and private and the provider notifies view-data changes;
#   * WorkManager drives refresh, exactly as #51.

import re
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KOTLIN = "android/app/src/main/java/com/portfoliarr/app"
WIDGET = f"{KOTLIN}/widget"
TEST_SRC = "android/app/src/test/java/com/portfoliarr/app"
MANIFEST = "android/app/src/main/AndroidManifest.xml"
RES = "android/app/src/main/res"

WATCHLIST_REFRESH_ACTION = (
    "com.portfoliarr.app.widget.action.WATCHLIST_REFRESH")
WATCHLIST_LIST_REF = "R.id.widget_watchlist_list"


def source(path):
    return (ROOT / path).read_text()


def code(path):
    text = source(path)
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    text = re.sub(r"^\s*//.*$", "", text, flags=re.MULTILINE)
    return text


def _xml_root(path):
    return ET.parse(ROOT / path).getroot()


def _attr(element, local_name):
    for key, value in element.attrib.items():
        if key.rsplit("}", 1)[-1] == local_name:
            return value
    return None


def _find_by_id(root, view_id):
    for element in root.iter():
        value = _attr(element, "id")
        if value is not None and value.rsplit("/", 1)[-1] == view_id:
            return element
    return None


# ── Manifest: provider (private), service (private), config (exported) ───

def test_watchlist_provider_declared_in_manifest():
    manifest = source(MANIFEST)
    assert ".widget.WatchlistWidgetProvider" in manifest
    assert "android.appwidget.action.APPWIDGET_UPDATE" in manifest
    assert WATCHLIST_REFRESH_ACTION in manifest
    assert "@xml/widget_watchlist_info" in manifest
    block = manifest[manifest.index("WatchlistWidgetProvider"):]
    block = block[:block.index("</receiver>")]
    assert 'android:exported="false"' in block


def test_watchlist_service_declared_and_private():
    manifest = source(MANIFEST)
    assert ".widget.WatchlistWidgetService" in manifest
    assert "android.permission.BIND_REMOTEVIEWS" in manifest
    block = manifest[manifest.index(".widget.WatchlistWidgetService"):]
    block = block[:block.index("/>")]
    assert 'android:exported="false"' in block


def test_watchlist_config_activity_exported():
    manifest = source(MANIFEST)
    assert ".widget.WatchlistWidgetConfigActivity" in manifest
    assert "android.appwidget.action.APPWIDGET_CONFIGURE" in manifest
    block = manifest[manifest.index("WatchlistWidgetConfigActivity"):]
    block = block[:block.index("</activity>")]
    assert 'android:exported="true"' in block
    match = re.search(r'android:configChanges="([^"]+)"', block)
    assert match, "the watchlist config activity must declare configChanges"
    assert {"orientation", "screenSize"} <= set(match.group(1).split("|")), \
        "the watchlist config screen must keep its state on rotation"


# ── Provider metadata ────────────────────────────────────────────────────

def test_watchlist_info_metadata():
    xml = source(f"{RES}/xml/widget_watchlist_info.xml")
    for attr in (
        'android:minWidth="260dp"',
        'android:minHeight="160dp"',
        'android:minResizeWidth="260dp"',
        'android:minResizeHeight="160dp"',
        'android:previewImage="@drawable/widget_preview_watchlist_img"',
        'android:targetCellWidth="3"',
        'android:targetCellHeight="2"',
        'android:resizeMode="horizontal|vertical"',
        'android:updatePeriodMillis="0"',
        'android:configure="com.portfoliarr.app.widget.WatchlistWidgetConfigActivity"',
        'android:initialLayout="@layout/widget_watchlist"',
        'android:previewLayout="@layout/widget_preview_watchlist"',
        'xmlns:tools="http://schemas.android.com/tools"',
        'tools:targetApi="s"',
    ):
        assert attr in xml, f"widget_watchlist_info.xml is missing {attr}"


# ── Layouts ──────────────────────────────────────────────────────────────

def test_watchlist_main_layout_ids():
    root = _xml_root(f"{RES}/layout/widget_watchlist.xml")
    for view_id in ("widget_watchlist_root", "widget_watchlist_title",
                    "widget_watchlist_asof", "widget_watchlist_refresh",
                    "widget_watchlist_refresh_button",
                    "widget_watchlist_empty", "widget_watchlist_list"):
        assert _find_by_id(root, view_id) is not None, \
            f"widget_watchlist.xml lacks {view_id}"
    button = _find_by_id(root, "widget_watchlist_refresh_button")
    assert _attr(button, "layout_width") == "48dp", \
        "widget_watchlist_refresh_button must be a 48dp tap target (layout_width)"
    assert _attr(button, "layout_height") == "48dp", \
        "widget_watchlist_refresh_button must be 48dp tall (the header row " \
        "is wrap_content, so match_parent would collapse it)"
    assert any(_attr(el, "contentDescription") for el in button.iter()), \
        "widget_watchlist_refresh_button must carry a contentDescription"
    empty = _find_by_id(root, "widget_watchlist_empty")
    assert _attr(empty, "maxLines") == "3", \
        "widget_watchlist_empty must wrap to at most 3 lines"
    list_view = _find_by_id(root, "widget_watchlist_list")
    assert _attr(list_view, "visibility") == "gone", \
        "the watchlist list must start gone so it never flashes empty"
    assert list_view.tag.rsplit("}", 1)[-1] == "ListView"
    assert _attr(list_view, "scrollbars") == "vertical", \
        "the watchlist ListView must show vertical scrollbars"
    assert _attr(list_view, "divider") == "@color/widget_border", \
        "the watchlist ListView rows must divide with @color/widget_border"


def test_watchlist_item_layout_ids():
    root = _xml_root(f"{RES}/layout/widget_watchlist_item.xml")
    for view_id in ("watchlist_item_root", "watchlist_item_symbol",
                    "watchlist_item_price", "watchlist_item_change"):
        assert _find_by_id(root, view_id) is not None, \
            f"widget_watchlist_item.xml lacks {view_id}"
    row_root = _find_by_id(root, "watchlist_item_root")
    assert _attr(row_root, "minHeight") == "40dp", \
        "watchlist rows must be at least 40dp tall"
    vertical_padding = (
        _attr(row_root, "paddingVertical") == "6dp"
        or (_attr(row_root, "paddingTop") == "6dp"
            and _attr(row_root, "paddingBottom") == "6dp")
    )
    assert vertical_padding, \
        "watchlist rows must carry 6dp of vertical padding"
    price = _find_by_id(root, "watchlist_item_price")
    assert _attr(price, "textColor") == "@color/widget_text", \
        "the row price must use the main widget text color"
    assert _attr(price, "textDirection") == "ltr", \
        "the row price must stay left-to-right"
    change = _find_by_id(root, "watchlist_item_change")
    assert _attr(change, "minWidth") == "56dp", \
        "the change column must reserve a fixed width so prices align"
    assert _attr(change, "gravity") == "end", \
        "the change column must right-align its text"
    assert _attr(change, "textDirection") == "ltr", \
        "the change text must stay left-to-right"


def test_preview_layouts_exist():
    source(f"{RES}/layout/widget_preview_portfolio.xml")
    preview = source(f"{RES}/layout/widget_preview_watchlist.xml")
    assert preview.strip(), "widget_preview_watchlist.xml is empty"
    assert "<ListView" not in preview, \
        "the watchlist picker preview must not use a ListView the launcher " \
        "cannot bind outside a widget host"


# ── Provider: scheduling, refresh tap, view-data notification ────────────

def test_provider_schedules_and_notifies():
    provider = code(f"{WIDGET}/WatchlistWidgetProvider.kt")
    assert "PeriodicWorkRequest" in provider
    assert "enqueueUniquePeriodicWork" in provider
    assert "30" in provider and "MINUTES" in provider
    assert "ExistingPeriodicWorkPolicy.UPDATE" in provider
    assert "ExistingPeriodicWorkPolicy.KEEP" not in provider
    assert "setBackoffCriteria" in provider and "BackoffPolicy.EXPONENTIAL" in provider
    assert "onDisabled" in provider and "cancelUniqueWork" in provider
    assert "OneTimeWorkRequest" in provider
    assert "ExistingWorkPolicy.REPLACE" in provider, \
        "immediate refresh must replace a queued request"
    assert "ExistingWorkPolicy.KEEP" not in provider
    assert "fun cancelAll" in provider and "fun repaintAll" in provider
    assert "ACTION_CONFIGURATION_CHANGED" in provider
    assert WATCHLIST_REFRESH_ACTION in provider
    assert "notifyAppWidgetViewDataChanged" in provider
    assert WATCHLIST_LIST_REF in provider


# ── The read path: bearer watchlist only, never the session cookie ───────

def test_worker_uses_bearer_watchlist_and_never_cookie():
    api = code(f"{WIDGET}/WidgetApi.kt")
    assert "/api/widget/watchlist" in api
    assert '"Bearer ' in api
    worker = code(f"{WIDGET}/WatchlistWidgetWorker.kt")
    assert "fetchWatchlist" in worker
    read_path = (
        worker
        + code(f"{WIDGET}/WatchlistWidgetProvider.kt")
        + code(f"{WIDGET}/WatchlistWidgetRenderer.kt")
        + code(f"{WIDGET}/WatchlistWidgetFactory.kt")
        + code(f"{WIDGET}/WatchlistWidgetService.kt")
    )
    for forbidden in ("CookieManager", "SecretStore", '"Cookie"', "LocalStorage"):
        assert forbidden not in read_path, \
            f"the widget read path must not touch {forbidden}"


def test_worker_clears_config_on_unauthorized():
    worker = code(f"{WIDGET}/WatchlistWidgetWorker.kt")
    assert "UnauthorizedException" in worker
    assert "clearTokenIfCurrent" in worker, \
        "a revoked token is cleared generation-guarded, so a stale worker " \
        "cannot clobber a newer config"
    assert "store.remove(" not in worker, \
        "the 401 path must not delete the whole widget config"


def test_worker_prunes_orphans_and_honours_stop():
    worker = code(f"{WIDGET}/WatchlistWidgetWorker.kt")
    assert "removeOrphans" in worker, \
        "ids the launcher no longer hosts must be pruned on each pass"
    assert "isStopped" in worker, \
        "a stopped worker must not write results into the store"


def test_factory_uses_the_payload_parser():
    factory = code(f"{WIDGET}/WatchlistWidgetFactory.kt")
    assert "WatchlistPayload" in factory, \
        "rows must come from the shared WatchlistPayload parser"
    combined = factory + code(f"{WIDGET}/WatchlistWidgetRenderer.kt")
    assert "truncatedCount" in combined, \
        "the over-cap remainder must surface as a footer, not vanish"
    assert "getLoadingView" in factory, \
        "the loading view must be overridden while rows are (re)built"
    assert "watchlist_item_root" in factory, \
        "the factory must label each row by its watchlist_item_root"
    assert "widget_a11y_row" in factory, \
        "each row must carry the widget_a11y_row content description"


def test_watchlist_renderer_wires_refresh_button():
    renderer = code(f"{WIDGET}/WatchlistWidgetRenderer.kt")
    assert re.search(
        r"setOnClickPendingIntent\(\s*R\.id\.widget_watchlist_refresh_button",
        renderer,
    ), "the 48dp watchlist refresh button must carry the refresh click"
    assert "setPendingIntentTemplate" in renderer, \
        "rows must open the app via the collection pending-intent template"
    assert "R.id.widget_watchlist_list" in renderer
    assert "widget_prices_unavailable" in renderer
    assert 'showMessage(context, views, "—")' not in renderer
    refresh = renderer[renderer.index("fun refreshPending"):]
    assert "EXTRA_APPWIDGET_ID" in refresh


def test_factory_row_taps_colors_and_loading():
    factory = code(f"{WIDGET}/WatchlistWidgetFactory.kt")
    assert factory.count("setOnClickFillInIntent") >= 3, \
        "every row branch must set a fill-in intent so taps open the app"
    assert "row.change ?: row.changePct" in factory
    assert "View.GONE" in factory and "View.VISIBLE" in factory
    for view_id in ("watchlist_item_symbol", "watchlist_item_price",
                    "watchlist_item_change"):
        assert f"R.id.{view_id}" in factory
    assert factory.count("setTextColor") >= 9, \
        "every branch must reset all three row text colors"


def test_preview_image_drawable_exists():
    drawable = source(f"{RES}/drawable/widget_preview_watchlist_img.xml")
    assert drawable.strip(), "the API 24-30 preview drawable must not be empty"


def test_factory_reads_only_cache():
    factory = code(f"{WIDGET}/WatchlistWidgetFactory.kt")
    assert "WidgetStore" in factory
    assert "payload" in factory
    for forbidden in ("HttpURLConnection", "fetch(", "fetchWatchlist",
                      "WidgetApi", "CookieManager", "SecretStore", "URL("):
        assert forbidden not in factory, \
            f"the factory must paint from cache only; found {forbidden}"


# ── Connect screen: saved session, watchlist scope, result hand-off ──────

def test_config_uses_saved_session_and_watchlist_scope():
    config = code(f"{WIDGET}/WatchlistWidgetConfigActivity.kt")
    assert "SecretStore" in config
    assert "CookieHeader" in config
    assert "SESSION_COOKIE_NAME" in config
    assert "createWatchlistToken" in config


def test_config_sets_result_canceled_then_ok():
    config = code(f"{WIDGET}/WatchlistWidgetConfigActivity.kt")
    assert "RESULT_CANCELED" in config
    cancel_pos = config.index("RESULT_CANCELED")
    ok_pos = config.index("RESULT_OK", cancel_pos + 1)
    assert 0 <= cancel_pos < ok_pos
    assert "EXTRA_APPWIDGET_ID" in config


# ── Purity, JVM suite, logging, strings ──────────────────────────────────

def test_watchlist_format_is_pure():
    fmt = code(f"{WIDGET}/WatchlistFormat.kt")
    assert "android." not in fmt
    assert "androidx." not in fmt


def test_jvm_watchlist_suite_exists():
    suite_path = f"{TEST_SRC}/WatchlistFormatTest.kt"
    suite = source(suite_path)
    assert "package com.portfoliarr.app" in suite
    assert "android." not in code(suite_path)
    for name in ("priceText", "changePercentText", "isUp"):
        assert name in suite, f"the JVM suite must cover {name}"


def test_new_watchlist_jvm_suites_exist_and_stay_pure():
    for rel in (
        "widget/WatchlistPayloadContractTest.kt",
        "widget/WidgetApiBehaviorTest.kt",
        "widget/WidgetDecisionBehaviorTest.kt",
        "widget/WidgetSummaryContractTest.kt",
    ):
        suite_path = f"{TEST_SRC}/{rel}"
        assert (ROOT / suite_path).is_file(), f"{rel} is missing"
        assert "android." not in code(suite_path), \
            f"{rel} must run on a plain JVM (no android.* imports)"


def test_no_secret_logging_in_watchlist_code():
    for path in (ROOT / WIDGET).glob("Watchlist*.kt"):
        assert "Log." not in path.read_text(), \
            f"{path.name} logs; the widget code must never log credentials"


def test_fetch_watchlist_body_presents_bearer_only():
    api = code(f"{WIDGET}/WidgetApi.kt")
    start = api.index("fun fetchWatchlist")
    body = api[start:]
    nxt = re.search(r"\n\s+(?:private\s+)?fun\s", body[1:])
    if nxt is not None:
        body = body[:nxt.start() + 1]
    assert "Cookie" not in body, "fetchWatchlist must never present the session cookie"
    assert "Authorization" in body
    assert "Bearer" in body or "BEARER_PREFIX" in body


def test_config_passes_replace_token_id():
    config = code(f"{WIDGET}/WatchlistWidgetConfigActivity.kt")
    assert "secretOrigin" in config, \
        "reconnect must compare the saved secret's origin before replacing"
    assert "replaceId" in config, \
        "at the cap the connect screen must offer token replacement"
    assert "createWatchlistToken(url, cookie, replaceId)" in config
    api = code(f"{WIDGET}/WidgetApi.kt")
    assert "replaceTokenId" in api
    assert "replace_token_id" in api


def test_watchlist_strings_exist_and_are_ascii():
    strings = source(f"{RES}/values/strings.xml")
    used = set()
    for path in (ROOT / WIDGET).glob("Watchlist*.kt"):
        used.update(re.findall(r"R\.string\.(widget_\w+)", path.read_text()))
    assert used, "no widget strings are referenced by the watchlist code"
    for name in sorted(used):
        assert f'name="{name}"' in strings, f"strings.xml is missing {name}"
    for line in strings.splitlines():
        if 'name="widget_watchlist' in line:
            line.encode("ascii")


def test_watchlist_a11y_and_action_strings_exist_and_are_ascii():
    strings = source(f"{RES}/values/strings.xml")
    assert re.search(r'<string name="widget_today">Day</string>', strings), \
        'widget_today must read "Day" in the age/day line'
    for name in (
        "widget_asof_stale",
        "widget_a11y_portfolio",
        "widget_a11y_watchlist",
        "widget_a11y_watchlist_one",
        "widget_a11y_unavailable",
        "widget_unknown_time",
        "widget_a11y_row",
        "widget_a11y_row_unavailable",
        "widget_a11y_up",
        "widget_a11y_down",
        "widget_a11y_day_vs_prev",
        "widget_connecting",
        "widget_config_pick_label",
        "widget_config_empty",
        "widget_config_portfolio_selected",
        "widget_action_connect",
        "widget_action_retry",
        "widget_action_open_app",
    ):
        assert f'name="{name}"' in strings, f"strings.xml is missing {name}"
    for line in strings.splitlines():
        if 'name="widget_' in line:
            line.encode("ascii")  # raises on non-ASCII widget text


def test_removed_watchlist_string_names_are_absent():
    strings = source(f"{RES}/values/strings.xml")
    layouts = {path.name: path.read_text()
               for path in (ROOT / RES / "layout").glob("*.xml")}
    for name in (
        "widget_config_connect",
        "widget_config_retry",
        "widget_config_open_app",
        "widget_watchlist_config_connect",
        "widget_watchlist_config_retry",
        "widget_watchlist_config_open_app",
        "widget_watchlist_config_loading",
    ):
        assert f'name="{name}"' not in strings, \
            f"strings.xml must not define the removed {name}"
        for filename, text in layouts.items():
            assert name not in text, \
                f"{filename} must not reference the removed {name}"
