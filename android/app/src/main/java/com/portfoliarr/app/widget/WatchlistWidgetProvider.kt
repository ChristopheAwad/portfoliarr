package com.portfoliarr.app.widget

import android.appwidget.AppWidgetManager
import android.appwidget.AppWidgetProvider
import android.content.Context
import android.content.Intent
import android.os.Bundle
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import com.portfoliarr.app.R
import java.util.concurrent.TimeUnit

/**
 * The watchlist widget's system-facing shell (#59), sibling of
 * PortfolioWidgetProvider: repaints on update/resize, cleans up per-widget
 * state on delete, and owns the WorkManager schedule.
 *
 * WorkManager, not updatePeriodMillis: the system's own widget timer is
 * unreliable and will not run while the device is asleep. A periodic Worker
 * gets a bounded background window and survives reboots. The schedule only
 * exists while at least one widget is on the home screen.
 *
 * This provider, unlike #51's, backs a RemoteViews collection (a ListView):
 * after a fetch the list adapter must be told the data changed, which is what
 * notifyAppWidgetViewDataChanged does.
 *
 * exported="false" is deliberate: the system still delivers APPWIDGET_UPDATE,
 * and no other app can poke the provider.
 */
class WatchlistWidgetProvider : AppWidgetProvider() {

    override fun onUpdate(
        context: Context,
        appWidgetManager: AppWidgetManager,
        appWidgetIds: IntArray,
    ) {
        ensurePeriodic(context)
        for (appWidgetId in appWidgetIds) {
            WatchlistWidgetRenderer.render(context, appWidgetId)
        }
        appWidgetManager.notifyAppWidgetViewDataChanged(
            appWidgetIds, R.id.widget_watchlist_list)
        refreshNow(context)
    }

    override fun onAppWidgetOptionsChanged(
        context: Context,
        appWidgetManager: AppWidgetManager,
        appWidgetId: Int,
        newOptions: Bundle,
    ) {
        WatchlistWidgetRenderer.render(context, appWidgetId)
    }

    override fun onDeleted(context: Context, appWidgetIds: IntArray) {
        val store = WidgetStore(context)
        for (appWidgetId in appWidgetIds) {
            store.remove(appWidgetId)
        }
    }

    override fun onEnabled(context: Context) {
        ensurePeriodic(context)
    }

    override fun onDisabled(context: Context) {
        cancelAll(context)
    }

    override fun onRestored(
        context: Context,
        oldAppWidgetIds: IntArray,
        newAppWidgetIds: IntArray,
    ) {
        super.onRestored(context, oldAppWidgetIds, newAppWidgetIds)
        // The launcher moved a widget to a new id (restore/migrate): carry
        // its config and cache across so the user need not reconnect.
        val store = WidgetStore(context)
        val count = minOf(oldAppWidgetIds.size, newAppWidgetIds.size)
        for (index in 0 until count) {
            store.migrateWidgetId(oldAppWidgetIds[index], newAppWidgetIds[index])
        }
        for (appWidgetId in newAppWidgetIds) {
            WatchlistWidgetRenderer.render(context, appWidgetId)
        }
        refreshNow(context)
    }

    override fun onReceive(context: Context, intent: Intent) {
        super.onReceive(context, intent)
        if (intent.action == ACTION_REFRESH) {
            refreshNow(context)
        } else if (intent.action == Intent.ACTION_CONFIGURATION_CHANGED) {
            repaintAll(context)
        }
    }

    companion object {
        const val ACTION_REFRESH =
            "com.portfoliarr.app.widget.action.WATCHLIST_REFRESH"

        private const val PERIODIC_WORK = "portfoliarr_watchlist_widget_periodic"
        private const val IMMEDIATE_WORK = "portfoliarr_watchlist_widget_now"
        private const val PERIOD_MINUTES = 30L

        @JvmStatic
        fun cancelAll(context: Context) {
            val workManager = WorkManager.getInstance(context)
            workManager.cancelUniqueWork(PERIODIC_WORK)
            workManager.cancelUniqueWork(IMMEDIATE_WORK)
        }

        @JvmStatic
        fun repaintAll(context: Context) {
            val appWidgetManager = AppWidgetManager.getInstance(context)
            val component = android.content.ComponentName(
                context, WatchlistWidgetProvider::class.java)
            val appWidgetIds = appWidgetManager.getAppWidgetIds(component)
            for (appWidgetId in appWidgetIds) {
                WatchlistWidgetRenderer.render(context, appWidgetId)
            }
            if (appWidgetIds.isNotEmpty()) {
                appWidgetManager.notifyAppWidgetViewDataChanged(
                    appWidgetIds, R.id.widget_watchlist_list)
            }
        }

        @JvmStatic
        fun refreshNow(context: Context) {
            val request = OneTimeWorkRequestBuilder<WatchlistWidgetWorker>()
                .setConstraints(networkConstraints())
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 5, TimeUnit.MINUTES)
                .build()
            WorkManager.getInstance(context).enqueueUniqueWork(
                IMMEDIATE_WORK, ExistingWorkPolicy.REPLACE, request)
        }

        @JvmStatic
        fun ensurePeriodic(context: Context) {
            val request = PeriodicWorkRequestBuilder<WatchlistWidgetWorker>(
                PERIOD_MINUTES, TimeUnit.MINUTES)
                .setConstraints(networkConstraints())
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 5, TimeUnit.MINUTES)
                .build()
            WorkManager.getInstance(context).enqueueUniquePeriodicWork(
                PERIODIC_WORK, ExistingPeriodicWorkPolicy.UPDATE, request)
        }

        private fun networkConstraints() = Constraints.Builder()
            .setRequiredNetworkType(NetworkType.CONNECTED)
            .build()
    }
}
