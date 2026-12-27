package com.portfoliarr.app.widget

import android.appwidget.AppWidgetManager
import android.content.ComponentName
import android.content.Context
import androidx.work.Worker
import androidx.work.WorkerParameters
import com.portfoliarr.app.MainActivity
import com.portfoliarr.app.R
import com.portfoliarr.app.StartGate
import java.io.IOException

/**
 * One refresh pass for every configured watchlist widget (#59).
 *
 * Reads the stored server URL and each widget's scoped token from app-private
 * preferences; never touches the WebView session. Widgets sharing a token
 * share one fetch. A 401 means the token was revoked (or its owner deleted):
 * the token is cleared (name/origin kept) so the widget shows its connect
 * state instead of retrying a dead credential forever. A body that fails
 * [WatchlistPayload.parse] is marked failed and never cached. Any other
 * failure keeps the cached numbers and asks WorkManager to retry (for HTTP:
 * only 408, 429, and 5xx). After the pass the list adapter is told the data
 * changed.
 *
 * Every write is a compare-and-write against the snapshot captured at the
 * start of the pass (generation + token + origin), so a reconnect or a
 * repointed server mid-flight drops the stale result. Widgets are painted
 * once at the end of the pass, whatever happened in between (M15).
 */
class WatchlistWidgetWorker(
    appContext: Context,
    params: WorkerParameters,
) : Worker(appContext, params) {

    /** One widget's identity at capture time: the compare key for writes,
     * plus its cached payload/freshness so an identical re-fetch can skip
     * the write entirely (M15). */
    private data class Target(
        val id: Int,
        val generation: Int,
        val origin: String,
        val payload: String?,
        val fetchedAt: Long,
        val attemptFailed: Boolean,
    )

    override fun doWork(): Result {
        val context = applicationContext
        val manager = AppWidgetManager.getInstance(context)
        val widgetIds = manager.getAppWidgetIds(
            ComponentName(context, WatchlistWidgetProvider::class.java))
        val store = WidgetStore(context)

        // Drop state for widgets the launcher no longer hosts (both kinds).
        // Guarded on a non-empty active set: an empty list can mean a
        // backup restore that has not run onRestored yet, and wiping every
        // stored widget in that window would lose real configs (L5).
        val portfolioIds = manager.getAppWidgetIds(
            ComponentName(context, PortfolioWidgetProvider::class.java))
        val activeIds = (portfolioIds + widgetIds).toSet()
        if (activeIds.isNotEmpty()) {
            store.removeOrphans(activeIds)
        }
        // No pre-fetch repaint (M15): the finally below paints exactly once
        // whatever happened, so a second identical paint here is pure cost.

        val serverUrl = context
            .getSharedPreferences("portfoliarr", Context.MODE_PRIVATE)
            .getString("server_url", null)
        if (serverUrl.isNullOrBlank() || !MainActivity.isAllowedUrl(serverUrl)) {
            // Nowhere to fetch from: paint the stored state once and stop.
            for (appWidgetId in widgetIds) {
                WatchlistWidgetRenderer.render(context, appWidgetId)
            }
            return Result.success()
        }
        val origin = StartGate.normalizeOrigin(serverUrl)

        // Capture one snapshot per widget up front; group by the token the
        // snapshot carried so a mid-pass reconnect cannot poison a write.
        val targetsByToken = LinkedHashMap<String, MutableList<Target>>()
        for (appWidgetId in widgetIds) {
            val widgetSnapshot = store.snapshot(appWidgetId)
            val token = widgetSnapshot.token ?: continue
            if (widgetSnapshot.origin != origin) continue
            targetsByToken.getOrPut(token) { mutableListOf() }.add(
                Target(
                    id = appWidgetId,
                    generation = widgetSnapshot.generation,
                    origin = widgetSnapshot.origin ?: origin,
                    payload = widgetSnapshot.payload,
                    fetchedAt = widgetSnapshot.fetchedAt,
                    attemptFailed = widgetSnapshot.attemptFailed,
                ))
        }

        var retry = false
        try {
            for ((token, targets) in targetsByToken) {
                if (isStopped) return Result.success()
                try {
                    val payload = WidgetApi.fetchWatchlist(serverUrl, token)
                    val parsed = WatchlistPayload.parse(payload)
                    // C1: a non-empty watchlist where EVERY quote failed is
                    // a degraded attempt, not fresh data — caching it would
                    // replace the last good prices with all-unavailable
                    // rows stamped as fresh. An empty watchlist (no symbols
                    // at all) and any payload passing isCacheable() (at
                    // least one row with both price and currency) are
                    // genuine results and cache normally.
                    val degraded = parsed != null &&
                        parsed.rows.isNotEmpty() &&
                        parsed.rows.none { it.price != null }
                    if (parsed != null && parsed.isCacheable()) {
                        // Server served_at wins over the phone clock when
                        // present, so freshness reflects server time.
                        val fetchedAt = parsed.servedAtMs
                            ?: System.currentTimeMillis()
                        for (target in targets) {
                            if (isStopped) return Result.success()
                            // Identical payload + timestamp and the last
                            // attempt already succeeded: skip the write
                            // (M15). A stale-served payload still needs its
                            // tint, so that case marks failed instead.
                            val unchanged = target.payload == payload &&
                                target.fetchedAt == fetchedAt &&
                                !target.attemptFailed
                            if (unchanged && !parsed.stale) continue
                            if (unchanged && parsed.stale) {
                                store.markFailedIfCurrent(
                                    target.id, target.generation, token,
                                    target.origin)
                                continue
                            }
                            store.saveResultIfCurrent(
                                target.id, target.generation, token, target.origin,
                                payload, fetchedAt)
                            if (parsed.stale) {
                                // Served from stale-while-revalidate cache:
                                // keep the numbers, tint them stale.
                                store.markFailedIfCurrent(
                                    target.id, target.generation, token,
                                    target.origin)
                            }
                        }
                    } else if (degraded) {
                        for (target in targets) {
                            if (isStopped) return Result.success()
                            store.markFailedIfCurrent(
                                target.id, target.generation, token, target.origin)
                        }
                    } else {
                        for (target in targets) {
                            if (isStopped) return Result.success()
                            store.markFailedIfCurrent(
                                target.id, target.generation, token, target.origin)
                        }
                    }
                } catch (e: WidgetApi.UnauthorizedException) {
                    for (target in targets) {
                        if (isStopped) return Result.success()
                        store.clearTokenIfCurrent(
                            target.id, target.generation, token, target.origin)
                    }
                } catch (e: IOException) {
                    for (target in targets) {
                        if (isStopped) return Result.success()
                        store.markFailedIfCurrent(
                            target.id, target.generation, token, target.origin)
                    }
                    retry = true
                } catch (e: WidgetApi.ApiException) {
                    for (target in targets) {
                        if (isStopped) return Result.success()
                        store.markFailedIfCurrent(
                            target.id, target.generation, token, target.origin)
                    }
                    if (e.code == 408 || e.code == 429 || e.code in 500..599) {
                        retry = true
                    }
                } catch (e: Exception) {
                    // One token's failure must not abort the whole pass.
                    for (target in targets) {
                        if (isStopped) return Result.success()
                        store.markFailedIfCurrent(
                            target.id, target.generation, token, target.origin)
                    }
                }
            }
        } finally {
            for (appWidgetId in widgetIds) {
                WatchlistWidgetRenderer.render(context, appWidgetId)
            }
            // The ListView items come from WatchlistWidgetFactory reading the
            // cached payload; re-rendering the main RemoteViews is not enough.
            manager.notifyAppWidgetViewDataChanged(
                widgetIds, R.id.widget_watchlist_list)
        }
        return if (retry) Result.retry() else Result.success()
    }
}
