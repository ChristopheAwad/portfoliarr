package com.portfoliarr.app.widget

import android.app.Activity
import android.appwidget.AppWidgetManager
import android.content.ComponentName
import android.content.Intent
import android.os.Bundle
import android.view.View
import android.widget.Button
import android.widget.ProgressBar
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import com.portfoliarr.app.CookieHeader
import com.portfoliarr.app.MainActivity
import com.portfoliarr.app.R
import com.portfoliarr.app.SecretStore
import com.portfoliarr.app.StartGate
import java.io.IOException
import java.util.concurrent.atomic.AtomicBoolean

/**
 * The watchlist widget connect screen (#59).
 *
 * Unlike #51's config screen there is no portfolio to pick: the watchlist
 * belongs to the signed-in person. It borrows the app's already-saved login
 * ONCE to mint a watchlist-scoped read-only token over the session API.
 * Only the token is stored, in this app's private widget preferences; the
 * session itself is never persisted here and never logged.
 *
 * There is deliberately no biometric prompt: a widget's numbers are on the
 * public home screen by design. The activity returns RESULT_CANCELED the
 * moment it starts (so backing out cancels the widget placement), then
 * RESULT_OK with the launcher's appWidgetId once a token is stored.
 *
 * While a token mint is in flight the screen is "busy": a progress bar
 * spins and the actions are disabled rather than looking tappable-but-dead.
 * When the screen is blocked (no server / no session) the Open-App button
 * no longer finishes this screen: it suspends onto the main app without
 * cancelling the placement, and returning re-runs the gate — the user may
 * just have set the server or signed in.
 */
class WatchlistWidgetConfigActivity : AppCompatActivity() {

    private var appWidgetId = AppWidgetManager.INVALID_APPWIDGET_ID
    private var serverUrl: String? = null
    private var cookieHeader: String? = null

    // Set in onDestroy: a mint that finishes after the user backed out
    // must not write its token (the placement is already cancelled) and
    // must revoke the just-minted server token instead of orphaning it.
    private val cancelled = AtomicBoolean(false)

    // Survives process death (rotation is handled by the manifest's
    // configChanges, so an in-flight mint is simply re-derived by the
    // initial path on recreation rather than preserved).
    private var busy = false
    private var blocked = false
    private var blockedMessageRes = R.string.widget_config_no_session

    // Set only by the Open-App button: the first onResume (right after
    // onCreate) is a no-op, a later one after a trip into the app while
    // blocked re-runs the init path.
    private var resumedOnce = false

    private lateinit var status: TextView
    private lateinit var progress: ProgressBar
    private lateinit var connect: Button
    private lateinit var retry: Button
    private lateinit var openApp: Button

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setResult(Activity.RESULT_CANCELED)
        appWidgetId = intent.getIntExtra(
            AppWidgetManager.EXTRA_APPWIDGET_ID,
            AppWidgetManager.INVALID_APPWIDGET_ID,
        )
        if (appWidgetId == AppWidgetManager.INVALID_APPWIDGET_ID) {
            finish()
            return
        }
        // This screen is exported for the launcher's configure flow, so
        // verify the id really belongs to THIS provider before spending a
        // session minting a token for it: a forged/mismatched id finishes
        // immediately (RESULT_CANCELED was already set above).
        val widgetInfo = AppWidgetManager.getInstance(this)
            .getAppWidgetInfo(appWidgetId)
        if (widgetInfo?.provider !=
            ComponentName(this, WatchlistWidgetProvider::class.java)
        ) {
            finish()
            return
        }

        setContentView(R.layout.activity_widget_watchlist_config)
        status = findViewById(R.id.watchlist_config_status)
        progress = findViewById(R.id.watchlist_config_progress)
        connect = findViewById(R.id.watchlist_config_connect)
        retry = findViewById(R.id.watchlist_config_retry)
        openApp = findViewById(R.id.watchlist_config_open_app)

        connect.setOnClickListener { connectWidget() }
        retry.setOnClickListener { connectWidget() }
        openApp.setOnClickListener {
            // Suspend onto the app instead of finishing: backing out here
            // would cancel the widget placement the user is trying to fix.
            resumedOnce = true
            startActivity(Intent(this, MainActivity::class.java))
        }

        savedInstanceState?.let { saved ->
            busy = saved.getBoolean(KEY_BUSY, false)
            blocked = saved.getBoolean(KEY_BLOCKED, false)
            blockedMessageRes = saved.getInt(
                KEY_BLOCKED_MESSAGE, R.string.widget_config_no_session)
        }

        if (initialize()) {
            showReady()
        }
    }

    override fun onResume() {
        super.onResume()
        // First resume (fresh create) is a no-op. After a trip into the
        // app via Open Portfoliarr, re-read the server/session the user may
        // just have fixed: success returns to the explainer + connect
        // state, failure shows the blocked state.
        if (resumedOnce) {
            resumedOnce = false
            if (initialize()) {
                showReady()
            }
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putBoolean(KEY_BUSY, busy)
        outState.putBoolean(KEY_BLOCKED, blocked)
        outState.putInt(KEY_BLOCKED_MESSAGE, blockedMessageRes)
    }

    override fun onDestroy() {
        // Any mint still in flight checks this before writing its token.
        cancelled.set(true)
        super.onDestroy()
    }

    /**
     * The gate: re-read the saved server URL and session and validate them
     * against each other before either is spent. On success the blocked
     * state is cleared and true is returned; on failure [showBlocked]
     * paints the reason and false is returned.
     */
    private fun initialize(): Boolean {
        serverUrl = getSharedPreferences("portfoliarr", MODE_PRIVATE)
            .getString("server_url", null)
        if (serverUrl.isNullOrBlank() || !MainActivity.isAllowedUrl(serverUrl!!)) {
            showBlocked(R.string.widget_config_no_server)
            return false
        }

        // The saved session only counts for the server it was saved
        // against: a repointed server_url must not spend a cookie minted
        // for another origin. Checked BEFORE the secret is loaded.
        val secretStore = SecretStore(this)
        if (secretStore.secretOrigin() != StartGate.normalizeOrigin(serverUrl)) {
            showBlocked(R.string.widget_config_no_session)
            return false
        }
        val sessionValue = secretStore.load()
        if (sessionValue.isNullOrBlank()) {
            showBlocked(R.string.widget_config_no_session)
            return false
        }
        // The widget API needs a Cookie header, and the cookie's name is
        // the one constant the server and app already agree on.
        cookieHeader = "${CookieHeader.SESSION_COOKIE_NAME}=$sessionValue"

        blocked = false
        return true
    }

    /** The ready state: explainer text, connect offered, nothing spinning. */
    private fun showReady() {
        busy = false
        progress.visibility = View.GONE
        status.setText(R.string.widget_watchlist_config_explainer)
        connect.visibility = View.VISIBLE
        connect.isEnabled = true
        retry.visibility = View.GONE
        openApp.visibility = View.GONE
    }

    private fun showBlocked(messageRes: Int) {
        blocked = true
        blockedMessageRes = messageRes
        busy = false
        progress.visibility = View.GONE
        status.setText(messageRes)
        connect.visibility = View.GONE
        connect.isEnabled = false
        retry.visibility = View.GONE
        retry.isEnabled = false
        openApp.visibility = View.VISIBLE
        openApp.isEnabled = true
    }

    /**
     * The one busy switch for the token mint: progress shown, the
     * connecting text set, and both actions disabled so a tap cannot
     * start a second mint. Button visibility is the caller's business:
     * connect stays visible-but-disabled on a first attempt and stays
     * hidden while a retry attempt runs; clearing busy re-enables them.
     */
    private fun setBusy(isBusy: Boolean, statusRes: Int? = null) {
        busy = isBusy
        progress.visibility = if (isBusy) View.VISIBLE else View.GONE
        if (statusRes != null) {
            status.setText(statusRes)
        }
        connect.isEnabled = !isBusy
        retry.isEnabled = !isBusy
        openApp.isEnabled = !isBusy
    }

    private fun connectWidget() {
        val url = serverUrl ?: return
        val cookie = cookieHeader ?: return

        // Replacing this widget's own previous token (if any) keeps the
        // server's per-user token cap from rejecting a reconnect.
        val replaceId = WidgetStore(this).tokenId(appWidgetId).takeIf { it > 0 }

        // Mint in flight: retry hides (it IS this attempt now), connect is
        // disabled but keeps whatever visibility it had — visible on a
        // first attempt, hidden while a retry runs.
        retry.visibility = View.GONE
        setBusy(true, R.string.widget_connecting)
        Thread {
            try {
                // A stale replace_token_id (revoked server-side, e.g. from
                // Preferences) answers 404: retry ONCE without it instead
                // of dead-ending the reconfigure.
                val created = try {
                    WidgetApi.createWatchlistToken(url, cookie, replaceId)
                } catch (e: WidgetApi.ApiException) {
                    if (e.code == 404 && replaceId != null) {
                        WidgetApi.createWatchlistToken(url, cookie, null)
                    } else {
                        throw e
                    }
                }
                // Cancelled mid-mint (backed out while the server answered):
                // the placement is already RESULT_CANCELED, so writing the
                // token would resurrect a widget that is not being placed.
                // Revoke the mint best-effort so its server slot is not
                // orphaned against the per-user cap.
                val widgetStillExists = try {
                    AppWidgetManager.getInstance(this)
                        .getAppWidgetInfo(appWidgetId) != null
                } catch (_: Exception) {
                    false
                }
                if (cancelled.get() || isFinishing || isDestroyed ||
                    !widgetStillExists
                ) {
                    try {
                        WidgetApi.deleteToken(url, cookie, created.id)
                    } catch (_: Exception) {
                        // Best effort: the slot frees itself on revoke/expiry
                        // of the row; never crash a dead screen's thread.
                    }
                } else {
                // Persist on this background thread first: saveConfig commits
                // synchronously, so the token is durable before the UI is
                // told the connect succeeded.
                val saved = WidgetStore(this).saveConfig(
                    appWidgetId,
                    created.token,
                    created.id,
                    "Watchlist",
                    StartGate.normalizeOrigin(url),
                )
                if (!saved) {
                    // Encryption/commit failed: nothing was stored, so the
                    // minted server token is an orphan — revoke it, then
                    // fail loudly instead of losing the token silently.
                    try {
                        WidgetApi.deleteToken(url, cookie, created.id)
                    } catch (_: Exception) {
                        // Best effort, as above.
                    }
                    runOnUiThread {
                        if (!cancelled.get() && !isFinishing && !isDestroyed) {
                            showConnectFailed(R.string.widget_config_error)
                        }
                    }
                } else {
                runOnUiThread {
                    if (!cancelled.get() && !isFinishing && !isDestroyed) {
                        // The system does NOT call onUpdate after a config
                        // screen closes; the first paint must be asked for.
                        // Paint the cleared cache now too: a coalesced KEEP
                        // refresh that already started only renders the ids
                        // it captured, so this closes the new-widget gap.
                        WatchlistWidgetRenderer.render(this, appWidgetId)
                        WatchlistWidgetProvider.ensurePeriodic(this)
                        WatchlistWidgetProvider.refreshNow(this)
                        val result = Intent().putExtra(
                            AppWidgetManager.EXTRA_APPWIDGET_ID, appWidgetId)
                        setResult(Activity.RESULT_OK, result)
                        finish()
                    }
                }
                }
                }
            } catch (e: WidgetApi.UnauthorizedException) {
                runOnUiThread {
                    if (!isFinishing && !isDestroyed) {
                        showBlocked(R.string.widget_config_no_session)
                    }
                }
            } catch (e: IOException) {
                runOnUiThread {
                    if (!isFinishing && !isDestroyed) {
                        showConnectFailed(R.string.widget_config_error)
                    }
                }
            } catch (e: WidgetApi.ApiException) {
                runOnUiThread {
                    if (!isFinishing && !isDestroyed) {
                        if (e.code == 409) {
                            showConnectFailed(R.string.widget_token_limit_reached)
                        } else {
                            showConnectFailed(R.string.widget_config_error)
                        }
                    }
                }
            } catch (e: Exception) {
                runOnUiThread {
                    if (!isFinishing && !isDestroyed) {
                        showConnectFailed(R.string.widget_config_error)
                    }
                }
            }
        }.start()
    }

    /**
     * Mint failure: progress stops, connect gives way to retry (both
     * re-enabled by [setBusy]), and Open-App is offered because recovering
     * from a token limit or a dead server starts in the app.
     */
    private fun showConnectFailed(messageRes: Int) {
        setBusy(false)
        status.setText(messageRes)
        connect.visibility = View.GONE
        retry.visibility = View.VISIBLE
        openApp.visibility = View.VISIBLE
    }

    private companion object {
        const val KEY_BUSY = "busy"
        const val KEY_BLOCKED = "blocked"
        const val KEY_BLOCKED_MESSAGE = "blockedMessage"
    }
}
