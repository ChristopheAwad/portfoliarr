package com.portfoliarr.app.widget

import android.app.PendingIntent
import android.appwidget.AppWidgetManager
import android.content.Context
import android.content.Intent
import android.content.res.Configuration
import android.os.Build
import android.os.Bundle
import android.util.SizeF
import android.view.View
import android.widget.RemoteViews
import androidx.annotation.RequiresApi
import androidx.core.content.ContextCompat
import com.portfoliarr.app.MainActivity
import com.portfoliarr.app.R
import com.portfoliarr.app.StartGate

/**
 * Paints one widget instance (#51).
 *
 * Three layouts by width bucket: SMALL (value + day change), MEDIUM (adds
 * total return), and WIDE (adds the portfolio name). The bucket comes from
 * the launcher's reported min/max widths and the current orientation via
 * [WidgetFormat.effectiveWidthDp] / [WidgetFormat.layoutForWidth], and a
 * painter must never touch a view id the chosen layout does not contain:
 * `widget_name` exists only in WIDE and `widget_total` only in MEDIUM/WIDE.
 * Every state degrades honestly: "no server", "tap to connect", a
 * placeholder while the first fetch is in flight, "prices unavailable"
 * when the stored snapshot is incomplete, and the cached numbers tinted
 * as stale when the last refresh failed. The root carries a combined
 * contentDescription so accessibility services read the whole widget in
 * one pass instead of hunting single-line, truncated views. The view set
 * is limited to what RemoteViews can inflate.
 */
object WidgetRenderer {

    fun render(context: Context, appWidgetId: Int) {
        val store = WidgetStore(context)
        val serverUrl = context
            .getSharedPreferences("portfoliarr", Context.MODE_PRIVATE)
            .getString("server_url", null)
        val hasServer = !serverUrl.isNullOrBlank() &&
            MainActivity.isAllowedUrl(serverUrl)
        val origin = if (serverUrl.isNullOrBlank()) "" else {
            StartGate.normalizeOrigin(serverUrl)
        }
        // One locked snapshot per paint: token, origin, payload, and the
        // timestamps below can never come from different config generations.
        val widgetSnapshot = store.snapshot(appWidgetId)
        // A token is only usable for the server it was issued for: a
        // repointed app must show "connect", never replay the old token.
        val hasToken = hasServer && widgetSnapshot.origin == origin &&
            !widgetSnapshot.token.isNullOrEmpty()
        val payloadJson = widgetSnapshot.payload
        // Re-validate the CACHE, not just the last response: an old build may
        // have stored a partial payload that must never be painted as fresh.
        val summary = WidgetSummary.readPayload(payloadJson)
        val status = WidgetFormat.status(hasServer, hasToken, summary != null)

        val manager = AppWidgetManager.getInstance(context)
        val options = manager.getAppWidgetOptions(appWidgetId)
        val minWidthDp = options.getInt(AppWidgetManager.OPTION_APPWIDGET_MIN_WIDTH)
        val maxWidthDp = options.getInt(AppWidgetManager.OPTION_APPWIDGET_MAX_WIDTH)
        val portrait = context.resources.configuration.orientation ==
            Configuration.ORIENTATION_PORTRAIT
        val widthDp = WidgetFormat.effectiveWidthDp(minWidthDp, maxWidthDp, portrait)
        val bucket = WidgetFormat.layoutForWidth(widthDp)

        // Paints one bucket's layout fully (state, tint, taps). Built once
        // per bucket per render; the size-map path below reuses each
        // bucket's RemoteViews for every SizeF in it.
        fun build(bucket: WidgetLayout): RemoteViews {
            val views = RemoteViews(
                context.packageName,
                when (bucket) {
                    WidgetLayout.SMALL -> R.layout.widget_small
                    WidgetLayout.MEDIUM -> R.layout.widget_medium
                    WidgetLayout.WIDE -> R.layout.widget_wide
                },
            )
            when (status) {
                WidgetStatus.NO_SERVER -> showMessage(
                    context, views, bucket, context.getString(R.string.widget_no_server))
                WidgetStatus.NO_TOKEN -> showMessage(
                    context, views, bucket, context.getString(R.string.widget_no_token))
                WidgetStatus.NO_DATA -> if (payloadJson != null ||
                    widgetSnapshot.attemptFailed) {
                    // No complete snapshot: either a legacy/partial cache or
                    // a failed first refresh. Show the truth, not numbers.
                    showUnavailable(context, views, bucket, widgetSnapshot)
                } else {
                    showMessage(context, views, bucket, "—")
                }
                WidgetStatus.READY -> try {
                    showData(context, views, bucket, widgetSnapshot, summary!!)
                } catch (e: Exception) {
                    // Painting must never crash the launcher.
                    showMessage(context, views, bucket,
                        context.getString(R.string.widget_error))
                }
            }
            views.setInt(
                R.id.widget_refresh, "setColorFilter",
                ContextCompat.getColor(context, R.color.widget_text_muted))
            // The 18dp icon alone is too small to tap reliably, so the click
            // target is its 48dp-wide container; the tint stays on the icon.
            views.setOnClickPendingIntent(
                R.id.widget_refresh_button, refreshPending(context, appWidgetId))
            // Tapping the body opens the app; when there is no usable token
            // the tap goes to the connect screen instead, which is the one
            // action that fixes the state.
            views.setOnClickPendingIntent(
                R.id.widget_root,
                if (status == WidgetStatus.NO_TOKEN) configPending(context, appWidgetId)
                else openAppPending(context),
            )
            return views
        }

        val sizes = widgetSizes(options)
        if (sizes.isNotEmpty()) {
            // API 31+: launcher-chosen sizes map each SizeF to the bucket
            // layout that fits it, so a resize never paints a layout picked
            // from a stale min/max pair.
            val byBucket = mutableMapOf<WidgetLayout, RemoteViews>()
            val sizeMap = sizes.associateWith { size ->
                val sizeBucket = WidgetFormat.layoutForWidth(size.width.toInt())
                byBucket.getOrPut(sizeBucket) { build(sizeBucket) }
            }
            manager.updateAppWidget(appWidgetId, sizedViews(sizeMap))
        } else {
            manager.updateAppWidget(appWidgetId, build(bucket))
        }
    }

    /**
     * The API 31+ size-map [RemoteViews] constructor, isolated behind an
     * [RequiresApi] helper so lint's NewApi check stays clean at the call
     * site (which is only reached when [widgetSizes] returned sizes, i.e.
     * on S+). The Map constructor itself is API 31 (S).
     */
    @RequiresApi(Build.VERSION_CODES.S)
    private fun sizedViews(sizeMap: Map<SizeF, RemoteViews>): RemoteViews =
        RemoteViews(sizeMap)

    /**
     * Launcher-reported widget sizes (API 31+), empty below S or when the
     * launcher reports none. Uses the typed Bundle overload on API 33+.
     */
    @Suppress("DEPRECATION")
    private fun widgetSizes(options: Bundle): List<SizeF> {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.S) return emptyList()
        val sizes = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            options.getParcelableArrayList(
                AppWidgetManager.OPTION_APPWIDGET_SIZES, SizeF::class.java)
        } else {
            options.getParcelableArrayList<SizeF>(
                AppWidgetManager.OPTION_APPWIDGET_SIZES)
        }
        return sizes ?: emptyList()
    }

    /**
     * Freshness label shared by the data and unavailable paints: a failed
     * attempt reads "stale …", otherwise "as of …", over the humanised
     * [WidgetFormat.ageText] (clock time today, "yesterday …" before that).
     */
    private fun freshnessText(
        context: Context,
        widgetSnapshot: WidgetStore.WidgetSnapshot,
        stale: Boolean,
    ): String {
        val age = WidgetFormat.ageText(
            widgetSnapshot.fetchedAt, System.currentTimeMillis())
            .ifEmpty { context.getString(R.string.widget_unknown_time) }
        return context.getString(
            if (stale) R.string.widget_asof_stale else R.string.widget_asof, age)
    }

    private fun showMessage(
        context: Context,
        views: RemoteViews,
        bucket: WidgetLayout,
        message: String,
    ) {
        views.setViewVisibility(R.id.widget_message, View.VISIBLE)
        views.setTextViewText(R.id.widget_message, message)
        views.setViewVisibility(R.id.widget_value, View.GONE)
        views.setViewVisibility(R.id.widget_asof, View.GONE)
        views.setViewVisibility(R.id.widget_day, View.GONE)
        if (bucket == WidgetLayout.WIDE) {
            views.setViewVisibility(R.id.widget_name, View.GONE)
        }
        if (bucket != WidgetLayout.SMALL) {
            views.setViewVisibility(R.id.widget_total, View.GONE)
        }
        views.setContentDescription(R.id.widget_root, message)
    }

    private fun showData(
        context: Context,
        views: RemoteViews,
        bucket: WidgetLayout,
        widgetSnapshot: WidgetStore.WidgetSnapshot,
        summary: WidgetSummary.Snapshot,
    ) {
        val totalValue = summary.totalValue
        val dayGain = summary.dayGain
        val dayPct = summary.dayGainPct
        val totalGain = summary.totalGain
        val totalPct = summary.totalGainPct
        val currency = summary.currency

        val valueText = WidgetFormat.valueWithCurrency(totalValue, currency)
        val dayChangeText = WidgetFormat.changeText(dayGain, dayPct)
        val totalChangeText = WidgetFormat.changeText(totalGain, totalPct)
        // A failed refresh keeps the last good numbers on screen and labels
        // the timestamp stale instead of blanking data the user already saw.
        val freshness = freshnessText(context, widgetSnapshot,
            stale = widgetSnapshot.attemptFailed)

        views.setViewVisibility(R.id.widget_value, View.VISIBLE)
        views.setTextViewText(R.id.widget_value, valueText)
        views.setViewVisibility(R.id.widget_message, View.GONE)

        views.setViewVisibility(R.id.widget_asof, View.VISIBLE)
        views.setTextViewText(R.id.widget_asof, freshness)
        views.setTextColor(
            R.id.widget_asof,
            ContextCompat.getColor(
                context,
                if (widgetSnapshot.attemptFailed) R.color.widget_stale
                else R.color.widget_text_muted))

        views.setViewVisibility(R.id.widget_day, View.VISIBLE)
        views.setTextViewText(
            R.id.widget_day,
            context.getString(R.string.widget_today) + " " + dayChangeText)
        views.setTextColor(
            R.id.widget_day,
            ContextCompat.getColor(
                context,
                if (WidgetFormat.isUp(dayGain)) R.color.widget_up
                else R.color.widget_down))

        // Freshest name wins: the payload's own portfolio_name, then the
        // name saved at connect time, then nothing. Resolved in every
        // bucket so TalkBack can name the portfolio even where the name
        // view itself is not painted.
        val displayName = summary.portfolioName ?: widgetSnapshot.portfolioName ?: ""
        if (bucket == WidgetLayout.WIDE) {
            if (displayName.isBlank()) {
                views.setViewVisibility(R.id.widget_name, View.GONE)
            } else {
                views.setViewVisibility(R.id.widget_name, View.VISIBLE)
                views.setTextViewText(R.id.widget_name, displayName)
            }
        }
        if (bucket != WidgetLayout.SMALL) {
            views.setViewVisibility(R.id.widget_total, View.VISIBLE)
            views.setTextViewText(
                R.id.widget_total,
                context.getString(R.string.widget_total) + " " + totalChangeText)
            views.setTextColor(
                R.id.widget_total,
                ContextCompat.getColor(
                    context,
                    if (WidgetFormat.isUp(totalGain)) R.color.widget_up
                    else R.color.widget_down))
        }

        // One combined description for the whole widget: the visible lines
        // are single-line and truncate, so a screen reader pointed at the
        // root must still hear the value, both changes, and the freshness.
        views.setContentDescription(
            R.id.widget_root,
            if (displayName.isNotBlank()) {
                context.getString(
                    R.string.widget_a11y_portfolio_named,
                    valueText,
                    context.getString(R.string.widget_a11y_day_vs_prev),
                    dayChangeText,
                    context.getString(R.string.widget_total),
                    totalChangeText,
                    freshness,
                    displayName,
                )
            } else {
                context.getString(
                    R.string.widget_a11y_portfolio,
                    valueText,
                    context.getString(R.string.widget_a11y_day_vs_prev),
                    dayChangeText,
                    context.getString(R.string.widget_total),
                    totalChangeText,
                    freshness,
                )
            })
    }

    /**
     * The stored snapshot failed the completeness contract, or no complete
     * one exists yet. Keep an old timestamp when one is available, tinted
     * stale, so a legacy partial cache cannot look fresh either.
     */
    private fun showUnavailable(
        context: Context,
        views: RemoteViews,
        bucket: WidgetLayout,
        widgetSnapshot: WidgetStore.WidgetSnapshot,
    ) {
        val unavailable = context.getString(R.string.widget_prices_unavailable)
        views.setViewVisibility(R.id.widget_message, View.VISIBLE)
        views.setTextViewText(R.id.widget_message, unavailable)
        views.setViewVisibility(R.id.widget_value, View.GONE)
        views.setViewVisibility(R.id.widget_day, View.GONE)
        if (bucket == WidgetLayout.WIDE) {
            views.setViewVisibility(R.id.widget_name, View.GONE)
        }
        if (bucket != WidgetLayout.SMALL) {
            views.setViewVisibility(R.id.widget_total, View.GONE)
        }
        val fetchedAt = widgetSnapshot.fetchedAt
        if (fetchedAt > 0L) {
            val freshness = freshnessText(context, widgetSnapshot, stale = true)
            views.setViewVisibility(R.id.widget_asof, View.VISIBLE)
            views.setTextViewText(R.id.widget_asof, freshness)
            views.setTextColor(
                R.id.widget_asof,
                ContextCompat.getColor(context, R.color.widget_stale))
            // Describe what is on screen only: the root tap opens the app,
            // so a "tap refresh" instruction here would be wrong.
            views.setContentDescription(
                R.id.widget_root,
                context.getString(
                    R.string.widget_a11y_unavailable, unavailable, freshness))
        } else {
            views.setViewVisibility(R.id.widget_asof, View.GONE)
            views.setContentDescription(R.id.widget_root, unavailable)
        }
    }

    private fun refreshPending(context: Context, appWidgetId: Int): PendingIntent {
        val intent = Intent(context, PortfolioWidgetProvider::class.java).apply {
            action = PortfolioWidgetProvider.ACTION_REFRESH
            putExtra(AppWidgetManager.EXTRA_APPWIDGET_ID, appWidgetId)
        }
        return PendingIntent.getBroadcast(
            context, appWidgetId, intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
    }

    private fun configPending(context: Context, appWidgetId: Int): PendingIntent {
        val intent = Intent(context, WidgetConfigActivity::class.java).apply {
            putExtra(AppWidgetManager.EXTRA_APPWIDGET_ID, appWidgetId)
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        return PendingIntent.getActivity(
            context, appWidgetId, intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
    }

    private fun openAppPending(context: Context): PendingIntent {
        val intent = Intent(context, MainActivity::class.java).apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        return PendingIntent.getActivity(
            context, 0, intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
    }
}
