# tests/test_android_widget.py
# =============================
# Contract pins for the Android home-screen widget (roadmap #51).
#
# pytest cannot compile Kotlin, so these are source/meta-tests in the same
# spirit as test_android_update.py and test_android_biometric.py: they lock
# the pieces of the Kotlin/Gradle/manifest/resource wiring that the feature
# depends on. Runtime behaviour is the on-device GUI gate's job; the pure
# formatting helper additionally has real JVM tests in CI (WidgetFormatTest).
#
# What genuinely matters here, and why each pin exists:
#   * the widget's read path must present ONLY the scoped bearer token —
#     if it ever reached for the session cookie, one home-screen gadget
#     would hold the whole account;
#   * the bearer route is /api/widget/summary and nothing else;
#   * the connect screen is the only place the saved session may appear,
#     it must return the appWidgetId the launcher gave it, and it must
#     never log the session or the token;
#   * WorkManager (2.9.1, the last compileSdk-34 release) drives refresh,
#     and the widget declares both sizes;
#   * no new network library sneaks in: HttpURLConnection + org.json.
#
# `code()` strips comments before ABSENCE assertions: the comment
# explaining why a forbidden construct is not used must not satisfy the
# check that it is absent.

import re
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KOTLIN = "android/app/src/main/java/com/portfoliarr/app"
WIDGET = f"{KOTLIN}/widget"
TEST_SRC = "android/app/src/test/java/com/portfoliarr/app"
MANIFEST = "android/app/src/main/AndroidManifest.xml"
RES = "android/app/src/main/res"
TOML = "android/gradle/libs.versions.toml"
GRADLE = "android/app/build.gradle.kts"

WIDGET_REFRESH_ACTION = "com.portfoliarr.app.widget.action.REFRESH"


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


def _assert_tap_target(root, view_id, layout_name, description=None):
    button = _find_by_id(root, view_id)
    assert button is not None, f"{layout_name} lacks {view_id}"
    assert _attr(button, "layout_width") == "48dp", \
        f"{layout_name}: {view_id} must be a 48dp tap target (layout_width)"
    assert _attr(button, "layout_height") in ("48dp", "match_parent"), \
        f"{layout_name}: {view_id} must be at least 48dp tall " \
        "(48dp, or the full widget height)"
    descriptions = [_attr(element, "contentDescription")
                    for element in button.iter()]
    if description is not None:
        assert description in descriptions, \
            f"{layout_name}: {view_id} must carry contentDescription {description}"
    else:
        assert any(descriptions), \
            f"{layout_name}: {view_id} must carry a contentDescription"


# ── Gradle: exact WorkManager pin, no other library ──────────────────────

def test_work_dependency_is_pinned_exactly():
    toml = source(TOML)
    assert re.search(r'^work\s*=\s*"2\.9\.1"$', toml, re.MULTILINE), \
        "WorkManager must be pinned to 2.9.1 (the compileSdk 34 release)"
    assert re.search(
        r'^androidx-work-runtime\s*=\s*\{[^}]*name\s*=\s*"work-runtime"',
        toml, re.MULTILINE,
    ), "libs.versions.toml declares the version but never the library alias"
    assert "implementation(libs.androidx.work.runtime)" in source(GRADLE)


# ── Provider metadata: two sizes, WorkManager refresh ────────────────────

def test_widget_info_has_both_sizes():
    xml = source(f"{RES}/xml/widget_info.xml")
    for attr in (
        'android:minWidth="110dp"',
        'android:minHeight="40dp"',
        'android:minResizeWidth="110dp"',
        'android:minResizeHeight="40dp"',
        'android:targetCellWidth="2"',
        'android:targetCellHeight="1"',
        'android:resizeMode="horizontal"',
        'android:updatePeriodMillis="0"',
        'android:configure="com.portfoliarr.app.widget.WidgetConfigActivity"',
        'android:initialLayout="@layout/widget_small"',
        'android:previewLayout="@layout/widget_preview_portfolio"',
        'android:previewImage="@drawable/widget_preview_portfolio_img"',
        'xmlns:tools="http://schemas.android.com/tools"',
        'tools:targetApi="s"',
    ):
        assert attr in xml, f"widget_info.xml is missing {attr}"


# ── Manifest: provider (private) + connect screen (exported) ─────────────

def test_manifest_declares_provider_and_config():
    manifest = source(MANIFEST)
    assert ".widget.PortfolioWidgetProvider" in manifest
    assert "android.appwidget.action.APPWIDGET_UPDATE" in manifest
    assert WIDGET_REFRESH_ACTION in manifest, \
        "the refresh tap broadcasts a custom action the provider must declare"
    assert "android.appwidget.provider" in manifest
    assert "@xml/widget_info" in manifest
    assert ".widget.WidgetConfigActivity" in manifest
    assert "android.appwidget.action.APPWIDGET_CONFIGURE" in manifest
    # The provider is private; the launcher-launched config screen must be
    # exported or the widget cannot be configured at all.
    provider_block = manifest[manifest.index("PortfolioWidgetProvider"):]
    provider_block = provider_block[:provider_block.index("</receiver>")]
    assert 'android:exported="false"' in provider_block
    config_block = manifest[manifest.index("WidgetConfigActivity"):]
    config_block = config_block[:config_block.index("</activity>")]
    assert 'android:exported="true"' in config_block


def test_manifest_config_activities_keep_rotation_state():
    manifest = source(MANIFEST)
    for activity in ("WidgetConfigActivity", "WatchlistWidgetConfigActivity"):
        block = manifest[manifest.index(activity):]
        block = block[:block.index("</activity>")]
        match = re.search(r'android:configChanges="([^"]+)"', block)
        assert match, f"{activity} must declare android:configChanges"
        handled = set(match.group(1).split("|"))
        assert {"orientation", "screenSize"} <= handled, \
            f"{activity} must keep rotation state (orientation|screenSize)"


# ── Layouts: the ids each size owns ──────────────────────────────────────

def test_layouts_have_required_ids():
    common = ("widget_root", "widget_value", "widget_message", "widget_day",
              "widget_asof", "widget_refresh", "widget_refresh_button")
    buckets = {
        "widget_small.xml": (common, ("widget_name", "widget_total")),
        "widget_medium.xml": (common + ("widget_total",), ("widget_name",)),
        "widget_wide.xml": (common + ("widget_name", "widget_total"), ()),
    }
    for filename, (required, forbidden) in buckets.items():
        root = _xml_root(f"{RES}/layout/{filename}")
        for view_id in required:
            assert _find_by_id(root, view_id) is not None, \
                f"{filename} lacks {view_id}"
        for view_id in forbidden:
            assert _find_by_id(root, view_id) is None, \
                f"{filename} must not carry {view_id}: its size bucket has " \
                "no room for it (the renderer paints bucket ids only there)"
        message = _find_by_id(root, "widget_message")
        # SMALL gets 3 lines so widget_no_server does not clip at 2-cell
        # width; the wider buckets keep 2.
        expected_lines = "3" if filename == "widget_small.xml" else "2"
        assert _attr(message, "maxLines") == expected_lines, \
            f"{filename}: widget_message must wrap to at most " \
            f"{expected_lines} lines"
        assert _attr(message, "singleLine") is None, \
            f"{filename}: widget_message must not be singleLine"
        _assert_tap_target(root, "widget_refresh_button", filename,
                           "@string/widget_refresh")


def test_widget_value_has_own_row_and_total_is_weighted():
    # MEDIUM/WIDE: widget_value is a direct child of the vertical content
    # column (its own full-width row, above Day/Total) and widget_total
    # is weighted 0dp so it can never squeeze its row neighbours. Every
    # layout's content column is centre-gravity so content does not
    # top-hug tall cells.
    for filename in ("widget_small.xml", "widget_medium.xml",
                     "widget_wide.xml", "widget_preview_portfolio.xml"):
        root = _xml_root(f"{RES}/layout/{filename}")
        parents = {child: parent for parent in root.iter()
                   for child in parent}
        column = next(
            (el for el in root.iter()
             if el.tag.rsplit("}", 1)[-1] == "LinearLayout"
             and _attr(el, "orientation") == "vertical"
             and _attr(el, "layout_weight") == "1"),
            None)
        assert column is not None, f"{filename} lacks a content column"
        assert _attr(column, "gravity") == "center_vertical", \
            f"{filename}: content column must centre content vertically"
        if filename in ("widget_medium.xml", "widget_wide.xml"):
            value = _find_by_id(root, "widget_value")
            assert parents[value] is column, \
                f"{filename}: widget_value must sit on its own row in " \
                "the content column, not share a row with day/total"
            assert _attr(value, "layout_width") == "match_parent", \
                f"{filename}: widget_value must span the full row width"
            total = _find_by_id(root, "widget_total")
            assert _attr(total, "layout_width") == "0dp", \
                f"{filename}: widget_total must be 0dp + weight, " \
                "never wrap_content"
            assert _attr(total, "layout_weight") is not None, \
                f"{filename}: widget_total must carry a layout_weight"


def test_pre_31_preview_image_drawable_exists():
    drawable = _xml_root(f"{RES}/drawable/widget_preview_portfolio_img.xml")
    assert drawable.tag.rsplit("}", 1)[-1] in ("shape", "layer-list", "vector"), \
        "the pre-31 preview image must be a shape/vector drawable"


# ── Config layouts: scrollable, announced, 48dp actions ──────────────────

def _assert_config_layout(filename, status_id, progress_id,
                          label_id=None, label_target=None):
    root = _xml_root(f"{RES}/layout/{filename}")
    assert root.tag.rsplit("}", 1)[-1] == "ScrollView", \
        f"{filename}: the config screen must scroll on small/rotated phones"
    status = _find_by_id(root, status_id)
    assert status is not None, f"{filename} lacks {status_id}"
    assert _attr(status, "accessibilityLiveRegion") == "polite", \
        f"{filename}: {status_id} must announce changes politely"
    assert _find_by_id(root, progress_id) is not None, \
        f"{filename} lacks {progress_id}"
    if label_id is not None:
        label = _find_by_id(root, label_id)
        assert label is not None, f"{filename} lacks {label_id}"
        label_for = _attr(label, "labelFor") or ""
        assert label_for.rsplit("/", 1)[-1] == label_target, \
            f"{filename}: {label_id} must be labelled for {label_target}"
    actions = {"@string/widget_action_connect",
               "@string/widget_action_retry",
               "@string/widget_action_open_app"}
    buttons = [el for el in root.iter()
               if el.tag.rsplit("}", 1)[-1].endswith("Button")]
    assert buttons, f"{filename} has no buttons"
    seen = set()
    for button in buttons:
        assert _attr(button, "minHeight") == "48dp", \
            f"{filename}: every config button must be at least 48dp tall"
        text = _attr(button, "text")
        assert text in actions, \
            f"{filename}: config buttons must use the shared action strings"
        seen.add(text)
    assert seen == actions, \
        f"{filename} must offer connect, retry, and open-app actions"


def test_config_layouts_accessibility_and_scroll():
    _assert_config_layout(
        "activity_widget_config.xml", "config_status", "config_progress",
        "config_portfolio_label", "config_portfolio")
    _assert_config_layout(
        "activity_widget_watchlist_config.xml", "watchlist_config_status",
        "watchlist_config_progress")


# ── Colors: text on the widget card must meet WCAG AA contrast ────────────

def _color_map(path):
    return dict(re.findall(
        r'<color name="([^"]+)">\s*(#[0-9A-Fa-f]{6,8})\s*</color>',
        source(path)))


def _relative_luminance(hex_color):
    digits = hex_color.lstrip("#")
    if len(digits) == 8:  # AARRGGBB carries its alpha first
        digits = digits[2:]
    channels = [int(digits[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
              for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(first, second):
    low, high = sorted((_relative_luminance(first),
                        _relative_luminance(second)))
    return (high + 0.05) / (low + 0.05)


def test_widget_colors_meet_contrast():
    for folder in ("values", "values-night"):
        colors = _color_map(f"{RES}/{folder}/colors.xml")
        for name in ("widget_bg", "widget_stale", "widget_text_muted",
                     "widget_border"):
            assert name in colors, f"{folder}/colors.xml lacks {name}"
        for name in ("widget_stale", "widget_text_muted"):
            ratio = _contrast(colors[name], colors["widget_bg"])
            assert ratio >= 4.5, \
                f"{folder}: {name} on widget_bg is {ratio:.2f}:1, below 4.5:1"
    background = _xml_root(f"{RES}/drawable/widget_background.xml")
    stroke = next((el for el in background.iter()
                   if el.tag.rsplit("}", 1)[-1] == "stroke"), None)
    assert stroke is not None, "widget_background.xml needs a <stroke> border"
    assert _attr(stroke, "width") == "1dp", \
        "the widget border stroke must be 1dp"
    assert _attr(stroke, "color") == "@color/widget_border", \
        "the widget border stroke must use @color/widget_border"


# ── Preview layouts: picker artwork, no collection views ─────────────────

def test_preview_layouts_exist():
    portfolio = source(f"{RES}/layout/widget_preview_portfolio.xml")
    watchlist = source(f"{RES}/layout/widget_preview_watchlist.xml")
    assert "12,345.60 CAD" in portfolio, \
        "the picker preview must show the real value format"
    assert "Day +50.00 (+1.02%)" in portfolio, \
        "the picker preview must show the real day-change format"
    assert "+1.42%" in watchlist, \
        "watchlist preview rows must show the painted change-percent format"
    assert "+4.20 (+1.42%)" not in watchlist, \
        "watchlist preview must not claim a money change the factory never paints"
    assert "<ListView" not in watchlist, \
        "the watchlist picker preview must not use a ListView the launcher " \
        "cannot bind outside a widget host"


# ── Provider: scheduling and the refresh tap ─────────────────────────────

def test_provider_schedules_periodic_work():
    provider = code(f"{WIDGET}/PortfolioWidgetProvider.kt")
    assert "PeriodicWorkRequest" in provider
    assert "enqueueUniquePeriodicWork" in provider
    assert "30" in provider and "MINUTES" in provider, \
        "the roadmap fixes the refresh at about 30 minutes"
    assert "ExistingPeriodicWorkPolicy.UPDATE" in provider, \
        "re-enabling/reconciling the widget must UPDATE the schedule " \
        "so backoff/constraints changes take effect"
    assert "ExistingPeriodicWorkPolicy.KEEP" not in provider
    assert "onDisabled" in provider and "cancelUniqueWork" in provider
    assert "BackoffPolicy.EXPONENTIAL" in provider and \
        "setBackoffCriteria" in provider, \
        "both work builders must back off exponentially (5 minutes)"


def test_provider_handles_refresh_action():
    provider = code(f"{WIDGET}/PortfolioWidgetProvider.kt")
    assert WIDGET_REFRESH_ACTION in provider
    assert "OneTimeWorkRequest" in provider
    assert "ExistingWorkPolicy.REPLACE" in provider, \
        "a manual refresh tap must REPLACE queued immediate work so " \
        "the tap always triggers a fresh fetch"
    assert "ExistingWorkPolicy.KEEP" not in provider


def test_provider_repaints_on_configuration_change():
    provider = code(f"{WIDGET}/PortfolioWidgetProvider.kt")
    assert "ACTION_CONFIGURATION_CHANGED" in provider and \
        "repaintAll(context)" in provider, \
        "a dark-mode flip must repaint from cache (no network fetch)"
    assert "fun cancelAll(context: Context)" in provider
    assert "fun repaintAll(context: Context)" in provider
    renderer = code(f"{WIDGET}/WidgetRenderer.kt")
    assert "OPTION_APPWIDGET_SIZES" in renderer and "SizeF" in renderer, \
        "API 31+ must paint the launcher's reported sizes (RemoteViews map)"
    assert "EXTRA_APPWIDGET_ID" in renderer, \
        "the refresh PendingIntent must carry the widget id"


def test_renderer_uses_widget_layout_buckets():
    # Pragmatic source pins for the bucket-aware renderer: it picks a layout
    # from the measured width, paints the stale age text, wires the 48dp
    # refresh target, and labels it for accessibility. That the small and
    # medium layouts lack widget_name / widget_total is pinned in
    # test_layouts_have_required_ids, so a bucket cannot paint an id its
    # layout does not carry.
    renderer = code(f"{WIDGET}/WidgetRenderer.kt")
    for token in ("WidgetLayout", "WidgetLayout.MEDIUM", "WidgetLayout.WIDE",
                  "effectiveWidthDp", "ageText", "widget_asof_stale",
                  "setContentDescription", "R.id.widget_name",
                  "R.id.widget_total", "R.id.widget_message"):
        assert token in renderer, f"WidgetRenderer.kt is missing {token}"
    assert re.search(
        r"setOnClickPendingIntent\(\s*R\.id\.widget_refresh_button",
        renderer,
    ), "the 48dp refresh button must carry the refresh click"


# ── The read path: bearer only, never the session cookie ─────────────────

def test_worker_uses_bearer_and_never_the_cookie():
    api = code(f"{WIDGET}/WidgetApi.kt")
    assert "/api/widget/summary" in api
    assert '"Bearer ' in api
    worker_files = (code(f"{WIDGET}/WidgetWorker.kt")
                    + code(f"{WIDGET}/PortfolioWidgetProvider.kt")
                    + code(f"{WIDGET}/WidgetRenderer.kt"))
    for forbidden in ("CookieManager", "SecretStore", '"Cookie"', "LocalStorage"):
        assert forbidden not in worker_files, \
            f"the widget read path must not touch {forbidden}"


def test_widget_api_has_bounded_timeouts():
    api = code(f"{WIDGET}/WidgetApi.kt")
    assert "15_000" in api, \
        "connect and read timeouts must be bounded"
    assert re.search(r"connectTimeout\s*=\s*TIMEOUT_MS", api), \
        "the connect timeout must use the shared bound"
    assert re.search(r"readTimeout\s*=\s*TIMEOUT_MS", api), \
        "the read timeout must use the shared bound"
    assert re.search(
        r"setInstanceFollowRedirects\(false\)|instanceFollowRedirects\s*=\s*false",
        api,
    ), "a redirect must never replay the bearer token to a new host"


def _function_body(text, name):
    start = text.index(f"fun {name}")
    rest = text[start:]
    nxt = re.search(r"\n\s+(?:private\s+)?fun\s", rest[1:])
    return rest if nxt is None else rest[:nxt.start() + 1]


def test_fetch_bodies_present_bearer_only_never_cookie():
    api = code(f"{WIDGET}/WidgetApi.kt")
    for name in ("fetchSummary", "fetchWatchlist"):
        body = _function_body(api, name)
        assert "Cookie" not in body, \
            f"{name} must never present the session cookie"
        assert "Authorization" in body, f"{name} must present a bearer credential"
        assert "Bearer" in body or "BEARER_PREFIX" in body, \
            f"{name} must build the Bearer header"


# ── Connect screen: saved session, correct result hand-off, no logging ───

def test_config_uses_saved_session():
    config = code(f"{WIDGET}/WidgetConfigActivity.kt")
    assert "SecretStore" in config
    assert "CookieHeader" in config
    assert "SESSION_COOKIE_NAME" in config
    endpoints = config + code(f"{WIDGET}/WidgetApi.kt")
    assert "/api/portfolios" in endpoints
    assert "/api/widget/tokens" in endpoints


def test_config_sets_result_canceled_then_ok():
    config = code(f"{WIDGET}/WidgetConfigActivity.kt")
    assert "RESULT_CANCELED" in config, \
        "backing out must cancel the widget placement"
    cancel_pos = config.index("RESULT_CANCELED")
    ok_pos = config.index("RESULT_OK", cancel_pos + 1)
    assert 0 <= cancel_pos < ok_pos, \
        "RESULT_CANCELED must be set before any success path"
    assert "EXTRA_APPWIDGET_ID" in config, \
        "the success result must carry the launcher's appWidgetId"


def test_no_secret_logging_in_widget_code():
    for path in (ROOT / WIDGET).glob("*.kt"):
        assert "Log." not in path.read_text(), \
            f"{path.name} logs; the widget code must never log credentials"


# ── Purity and the JVM suite ─────────────────────────────────────────────

def test_widget_format_is_pure():
    fmt = code(f"{WIDGET}/WidgetFormat.kt")
    assert "android." not in fmt, "WidgetFormat must carry no android.* imports"
    assert "androidx." not in fmt, "WidgetFormat must carry no androidx.* imports"
    enum = fmt[fmt.index("enum class WidgetLayout"):]
    assert enum.index("SMALL") < enum.index("MEDIUM") < enum.index("WIDE"), \
        "WidgetLayout must stay ordered SMALL, MEDIUM, WIDE"
    assert re.search(r"MEDIUM_MIN_WIDTH_DP\s*=\s*260\b", fmt), \
        "the medium layout starts where the total line fits (260dp)"
    assert re.search(r"WIDE_MIN_WIDTH_DP\s*=\s*320\b", fmt), \
        "the wide layout starts where the name line fits (320dp)"
    for pattern in (r"fun layoutForWidth\s*\(", r"fun isMedium\s*\(",
                    r"fun isWide\s*\(", r"fun effectiveWidthDp\s*\(",
                    r"fun formatAsOf\s*\(", r"fun ageText\s*\("):
        assert re.search(pattern, fmt), f"WidgetFormat must define {pattern}"
    assert re.search(r">=\s*WIDE_MIN_WIDTH_DP", fmt), \
        "isWide must switch at the wide minimum width"
    assert "TimeZone" in fmt, \
        "formatAsOf and ageText must take an explicit time zone"


def test_jvm_widget_suite_exists():
    suite_path = f"{TEST_SRC}/WidgetFormatTest.kt"
    suite = source(suite_path)
    assert "package com.portfoliarr.app" in suite
    assert "android." not in code(suite_path), "the suite must run on a plain JVM"
    for name in ("isWide", "isMedium", "layoutForWidth", "WidgetLayout",
                 "effectiveWidthDp", "formatAsOf", "ageText",
                 "formatMoney", "formatSignedMoney", "changeText",
                 "isUp", "status"):
        assert name in suite, f"the JVM suite must cover {name}"


def test_widget_summary_adapter_reads_raw_types():
    summary = code(f"{WIDGET}/WidgetSummary.kt")
    assert "android." not in summary, \
        "the completeness helper must stay JVM-testable"
    assert "androidx." not in summary, \
        "the completeness helper must stay JVM-testable"
    assert "JSONObject" in summary
    assert "JSONArray" in summary, \
        "unpriced must be checked as an array, not any truthy value"
    assert ".has(" in summary, \
        "a missing key must stay distinct from an explicit JSON null"
    assert ".opt(" in summary, \
        "raw values must be read without numeric coercion"
    assert "getDouble" not in summary, \
        "getDouble would coerce a string-typed number into a Double"
    assert "as? Number" in summary, \
        "only genuine JSON numbers may pass the numeric checks"
    assert "JSONObject.NULL" in summary, \
        "explicit JSON null must stay distinct from a number"


# ── Store cleanup and 401 fail-closed ────────────────────────────────────

def test_store_removes_per_widget_keys():
    provider = source(f"{WIDGET}/PortfolioWidgetProvider.kt")
    assert "onDeleted" in provider and "remove(" in provider, \
        "removing a widget must delete its stored config"
    assert "portfoliarr_widget" in source(f"{WIDGET}/WidgetStore.kt"), \
        "widget config lives in its own app-private prefs file"


def test_worker_clears_config_on_unauthorized():
    worker = code(f"{WIDGET}/WidgetWorker.kt")
    assert "UnauthorizedException" in worker, \
        "a revoked token is a 401 and must not be retried forever"
    assert "clearTokenIfCurrent" in worker, \
        "a revoked token is cleared generation-guarded, so a stale worker " \
        "cannot clobber a newer config"
    assert "store.remove(" not in worker, \
        "the 401 path must not delete the whole widget config"


def test_worker_prunes_orphans_and_honours_stop():
    worker = code(f"{WIDGET}/WidgetWorker.kt")
    assert "removeOrphans" in worker, \
        "ids the launcher no longer hosts must be pruned on each pass"
    assert "isStopped" in worker, \
        "a stopped worker must not write results into the store"


# ── Strings: every referenced widget string exists, ASCII only ───────────

def test_widget_strings_exist_and_are_ascii():
    strings = source(f"{RES}/values/strings.xml")
    used = set()
    for path in (ROOT / WIDGET).glob("*.kt"):
        used.update(re.findall(r"R\.string\.(widget_\w+)", path.read_text()))
    assert used, "no widget strings are referenced at all"
    for name in sorted(used):
        assert f'name="{name}"' in strings, f"strings.xml is missing {name}"
    for line in strings.splitlines():
        if 'name="widget_' in line:
            line.encode("ascii")  # raises on non-ASCII widget text


# ── Origin binding: a repointed server must not replay an old token ──────

def test_widget_read_path_is_origin_bound():
    combined = code(f"{WIDGET}/WidgetWorker.kt") + code(f"{WIDGET}/WidgetRenderer.kt")
    assert "normalizeOrigin" in combined, \
        "the server URL must be normalized before comparing origins"
    assert "snapshot(" in combined, \
        "worker and renderer must read one locked snapshot per widget"
    assert ".origin" in combined, \
        "the stored token's origin must be compared before fetching or painting"


# ── Backup exclusion: widget tokens never leave the device ───────────────

def test_backup_rules_exclude_widget_prefs():
    manifest = source(MANIFEST)
    assert 'android:dataExtractionRules="@xml/data_extraction_rules"' in manifest
    assert 'android:fullBackupContent="@xml/backup_rules"' in manifest
    assert 'android:allowBackup="true"' in manifest
    for name in ("backup_rules.xml", "data_extraction_rules.xml"):
        xml = source(f"{RES}/xml/{name}")
        assert "portfoliarr_widget.xml" in xml, f"{name} must exclude the widget prefs"
        assert "<exclude" in xml, f"{name} must carry an exclude rule"


# ── ServerUrl: the pure URL policy both activities delegate to ───────────

def test_server_url_policy_is_pure_and_delegated():
    path = f"{KOTLIN}/ServerUrl.kt"
    assert (ROOT / path).is_file(), "ServerUrl.kt must exist"
    policy = code(path)
    for name in ("isAllowedServerUrl", "isAllowedPageUrl", "isPrivateOrLocalHost"):
        assert name in policy, f"ServerUrl must define {name}"
    assert "import android" not in policy, "ServerUrl must stay JVM-pure"
    settings = code(f"{KOTLIN}/SettingsActivity.kt")
    assert "isAllowedServerUrl" in settings, \
        "the settings form must validate with the strict server rule"
    main = code(f"{KOTLIN}/MainActivity.kt")
    assert "isAllowedPageUrl" in main, \
        "the WebView page check must delegate to the page rule"


# ── Store: locked, generation-guarded ────────────────────────────────────

def test_widget_store_is_locked_and_guarded():
    store = code(f"{WIDGET}/WidgetStore.kt")
    assert "companion object" in store
    assert "LOCK" in store, "concurrent worker/provider writes must be locked"
    assert "clearTokenIfCurrent" in store, "the guarded clear must be defined"
    assert "PREFS_NAME" in store


# ── Build: org.json is a test-only dependency, fixture path is wired ─────

def test_org_json_is_a_test_only_dependency():
    toml = source(TOML)
    assert re.search(r'^orgJson\s*=\s*"20240303"$', toml, re.MULTILINE), \
        "org.json must be pinned to 20240303"
    assert re.search(
        r'^org-json\s*=\s*\{[^}]*module\s*=\s*"org\.json:json"',
        toml, re.MULTILINE,
    ), "libs.versions.toml must declare the org-json library alias"
    gradle = source(GRADLE)
    assert "testImplementation(libs.org.json)" in gradle
    assert "implementation(libs.org.json)" not in gradle, \
        "org.json ships with Android; it is needed on the JVM for tests only"
    assert "widgetFixturePath" in gradle, \
        "the JVM contract test must be handed the shared summary fixture"
    assert "widget_summary.json" in gradle
    assert "widgetWatchlistFixturePath" in gradle, \
        "the JVM watchlist contract test must be handed the shared fixture"
    assert "widget_watchlist.json" in gradle
    assert "widgetSummaryUnpricedFixturePath" in gradle, \
        "the JVM unpriced contract test must be handed the shared fixture"
    assert "widget_summary_unpriced.json" in gradle


def test_new_jvm_suites_exist_and_stay_pure():
    for rel in (
        "ServerUrlTest.kt",
        "widget/WidgetStoreTest.kt",
        "widget/WatchlistPayloadTest.kt",
        "widget/WidgetSummaryContractTest.kt",
        "widget/WatchlistPayloadContractTest.kt",
        "widget/WidgetApiBehaviorTest.kt",
        "widget/WidgetDecisionBehaviorTest.kt",
    ):
        suite_path = f"{TEST_SRC}/{rel}"
        assert (ROOT / suite_path).is_file(), f"{rel} is missing"
        assert "android." not in code(suite_path), \
            f"{rel} must run on a plain JVM"


# ── Config: origin-checked replace at the token cap ──────────────────────

def test_config_passes_replace_token_id():
    config = code(f"{WIDGET}/WidgetConfigActivity.kt")
    assert "secretOrigin" in config, \
        "reconnect must compare the saved secret's origin before replacing"
    assert "replaceId" in config, \
        "at the cap the connect screen must offer token replacement"
    assert "createToken(url, cookie, portfolio.id, replaceId)" in config
    api = code(f"{WIDGET}/WidgetApi.kt")
    assert "replaceTokenId" in api
    assert "replace_token_id" in api


# ── Strings: the two new messages, ASCII only ────────────────────────────

def test_new_widget_strings_exist_and_are_ascii():
    strings = source(f"{RES}/values/strings.xml")
    expected = {
        "widget_token_limit_reached":
            "Widget limit reached. Revoke a widget in Preferences, then try again.",
        "server_url_invalid_private_http":
            "Use an https address, or an http address on your own network.",
    }
    for name, text in expected.items():
        assert f'name="{name}"' in strings, f"strings.xml is missing {name}"
        assert text in strings, f"strings.xml text for {name} drifted"
        for line in strings.splitlines():
            if f'name="{name}"' in line:
                line.encode("ascii")  # raises on non-ASCII


# ── Strings: the frozen a11y/action set; the old config names are gone ────

def test_frozen_widget_strings_exist_and_are_ascii():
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


def test_removed_widget_string_names_are_absent():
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
