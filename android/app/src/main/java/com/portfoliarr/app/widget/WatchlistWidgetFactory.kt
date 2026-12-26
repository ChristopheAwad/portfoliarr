package com.portfoliarr.app.widget

import android.appwidget.AppWidgetManager
import android.content.Context
import android.content.Intent
import android.view.View
import android.widget.RemoteViews
import android.widget.RemoteViewsService
import androidx.core.content.ContextCompat
import com.portfoliarr.app.R

/**
 * Builds the watchlist widget's scrollable rows (#59) from the CACHED
 * payload only. It never performs network calls and never touches the
 * session — the Worker fetched and cached the data; this factory just
 * paints it. A symbol whose quote failed renders as "—" and stays in the
 * list, so the row set always matches the stored watchlist. When the server
 * truncated the list, one extra footer row says how many more were cut.
 *
 * The parsed payload is a single @Volatile reference, replaced wholesale on
 * every dataset change: binder threads calling getViewAt/getCount copy the
 * reference once and paint from that immutable snapshot, so a refresh can
 * never tear a row set in half.
 *
 * Every row (and the truncation footer) also sets a contentDescription on
 * its root built from the exact texts painted, so a screen reader hears
 * "symbol, price, up +x%" — or "price unavailable" — instead of three
 * separate truncated fragments.
 */
class WatchlistWidgetFactory(
    private val context: Context,
    intent: Intent,
) : RemoteViewsService.RemoteViewsFactory {

    private val appWidgetId: Int = intent.getIntExtra(
        AppWidgetManager.EXTRA_APPWIDGET_ID,
        AppWidgetManager.INVALID_APPWIDGET_ID,
    )

    @Volatile
    private var parsed: WatchlistPayload.Parsed? = null

    override fun onCreate() {
        // Nothing to allocate; onDataSetChanged loads the cached payload.
    }

    override fun onDataSetChanged() {
        parsed = try {
            val payload = WidgetStore(context).snapshot(appWidgetId).payload
            payload?.let { WatchlistPayload.parse(it) }
        } catch (e: Exception) {
            // A corrupt cache is treated as "no data"; never crash the launcher.
            null
        }
    }

    override fun getCount(): Int {
        val current = parsed ?: return 0
        return current.rows.size + if (current.truncatedCount > 0) 1 else 0
    }

    override fun getViewAt(position: Int): RemoteViews {
        val views = RemoteViews(
            context.packageName, R.layout.widget_watchlist_item)
        val current = parsed ?: run {
            views.setOnClickFillInIntent(R.id.watchlist_item_root, Intent())
            resetRowColors(views)
            return views
        }

        if (position == current.rows.size && current.truncatedCount > 0) {
            val footerText = context.getString(
                R.string.widget_watchlist_more, current.truncatedCount)
            views.setOnClickFillInIntent(R.id.watchlist_item_root, Intent())
            views.setTextViewText(R.id.watchlist_item_symbol, footerText)
            views.setContentDescription(R.id.watchlist_item_root, footerText)
            views.setTextViewText(R.id.watchlist_item_price, "")
            views.setTextViewText(R.id.watchlist_item_change, "")
            // Hide the unused columns so the symbol takes the full row.
            views.setViewVisibility(R.id.watchlist_item_price, View.GONE)
            views.setViewVisibility(R.id.watchlist_item_change, View.GONE)
            views.setTextColor(
                R.id.watchlist_item_symbol,
                ContextCompat.getColor(context, R.color.widget_text_muted))
            views.setTextColor(
                R.id.watchlist_item_price,
                ContextCompat.getColor(context, R.color.widget_text_muted))
            views.setTextColor(
                R.id.watchlist_item_change,
                ContextCompat.getColor(context, R.color.widget_text_muted))
            return views
        }

        val row = current.rows.getOrNull(position) ?: run {
            views.setOnClickFillInIntent(R.id.watchlist_item_root, Intent())
            resetRowColors(views)
            return views
        }
        views.setOnClickFillInIntent(R.id.watchlist_item_root, Intent())
        views.setViewVisibility(R.id.watchlist_item_price, View.VISIBLE)
        views.setViewVisibility(R.id.watchlist_item_change, View.VISIBLE)
        views.setTextViewText(R.id.watchlist_item_symbol, row.symbol)

        if (row.price == null || row.currency == null) {
            // The unavailable rendering for a symbol with no usable quote:
            // same texts and neutral (up) tint the missing-quote path has
            // always used, never a fabricated zero price.
            views.setTextViewText(R.id.watchlist_item_price, "—")
            views.setTextViewText(R.id.watchlist_item_change, "")
            views.setTextColor(
                R.id.watchlist_item_symbol,
                ContextCompat.getColor(context, R.color.widget_text))
            views.setTextColor(
                R.id.watchlist_item_price,
                ContextCompat.getColor(context, R.color.widget_text))
            views.setTextColor(
                R.id.watchlist_item_change,
                ContextCompat.getColor(context, R.color.widget_up))
            views.setContentDescription(
                R.id.watchlist_item_root,
                context.getString(
                    R.string.widget_a11y_row_unavailable, row.symbol))
            return views
        }

        val priceText = WatchlistFormat.priceText(row.price, row.currency)
        val pctText = WatchlistFormat.changePercentText(row.changePct)
        views.setTextViewText(R.id.watchlist_item_price, priceText)
        views.setTextViewText(R.id.watchlist_item_change, pctText)
        val up = WatchlistFormat.isUp(row.change ?: row.changePct ?: 0.0)
        views.setContentDescription(
            R.id.watchlist_item_root,
            if (pctText.isEmpty()) {
                "${row.symbol}, $priceText"
            } else {
                context.getString(
                    R.string.widget_a11y_row,
                    row.symbol,
                    priceText,
                    if (up) context.getString(R.string.widget_a11y_up)
                    else context.getString(R.string.widget_a11y_down),
                    pctText)
            })
        views.setTextColor(
            R.id.watchlist_item_symbol,
            ContextCompat.getColor(context, R.color.widget_text))
        views.setTextColor(
            R.id.watchlist_item_price,
            ContextCompat.getColor(context, R.color.widget_text))
        views.setTextColor(
            R.id.watchlist_item_change,
            ContextCompat.getColor(
                context,
                if (up) R.color.widget_up else R.color.widget_down))
        return views
    }

    private fun resetRowColors(views: RemoteViews) {
        views.setViewVisibility(R.id.watchlist_item_price, View.VISIBLE)
        views.setViewVisibility(R.id.watchlist_item_change, View.VISIBLE)
        views.setTextColor(
            R.id.watchlist_item_symbol,
            ContextCompat.getColor(context, R.color.widget_text))
        views.setTextColor(
            R.id.watchlist_item_price,
            ContextCompat.getColor(context, R.color.widget_text))
        views.setTextColor(
            R.id.watchlist_item_change,
            ContextCompat.getColor(context, R.color.widget_up))
    }

    override fun getLoadingView(): RemoteViews {
        val views = RemoteViews(
            context.packageName, R.layout.widget_watchlist_item)
        views.setOnClickFillInIntent(R.id.watchlist_item_root, Intent())
        views.setTextViewText(R.id.watchlist_item_symbol, "—")
        views.setTextViewText(R.id.watchlist_item_price, "")
        views.setTextViewText(R.id.watchlist_item_change, "")
        views.setViewVisibility(R.id.watchlist_item_price, View.VISIBLE)
        views.setViewVisibility(R.id.watchlist_item_change, View.VISIBLE)
        views.setTextColor(
            R.id.watchlist_item_symbol,
            ContextCompat.getColor(context, R.color.widget_text))
        views.setTextColor(
            R.id.watchlist_item_price,
            ContextCompat.getColor(context, R.color.widget_text))
        views.setTextColor(
            R.id.watchlist_item_change,
            ContextCompat.getColor(context, R.color.widget_up))
        return views
    }

    override fun getViewTypeCount(): Int = 1

    override fun getItemId(position: Int): Long = position.toLong()

    override fun hasStableIds(): Boolean = false

    override fun onDestroy() {
        parsed = null
    }
}
