package com.portfoliarr.app.widget

import android.app.Activity
import android.appwidget.AppWidgetManager
import android.content.ComponentName
import android.content.Intent
import android.os.Bundle
import android.view.View
import android.widget.AdapterView
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.ProgressBar
import android.widget.Spinner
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
 * The widget connect screen (#51).
 *
 * The launcher starts this when a widget is added (android:configure in
 * widget_info.xml). It borrows the app's already-saved login ONCE to list
 * portfolios over the session API, then asks the server to mint a scoped
 * read-only token for the chosen portfolio. Only the token is stored, in
 * this app's private widget preferences; the session itself is never
 * persisted here and never logged.
 *
 * There is deliberately no biometric prompt: a widget's numbers are on the
 * public home screen by design, so adding one is already an explicit choice
 * to show totals. The saved session is only used to create the token.
 *
 * The activity always returns: RESULT_CANCELED the moment it starts (so
 * backing out cancels the widget placement), then RESULT_OK with the
 * launcher's appWidgetId once a token is stored. That contract is what
 * makes the launcher actually place the widget.
 *
 * While a list load or a token mint is in flight the screen is "busy": a
 * progress bar spins and the actions are disabled rather than looking
 * tappable-but-dead. When the screen is blocked (no server / no session)
 * the Open-App button no longer finishes this screen: it suspends onto
 * the main app without cancelling the placement, and returning re-runs
 * the gate — the user may just have set the server or signed in.
 */
class WidgetConfigActivity : AppCompatActivity() {

    private var appWidgetId = AppWidgetManager.INVALID_APPWIDGET_ID
    private var serverUrl: String? = null
    private var cookieHeader: String? = null
    private var portfolios: List<WidgetApi.PortfolioRef> = emptyList()

    // Set in onDestroy: a mint that finishes after the user backed out
    // must not write its token (the placement is already cancelled) and
    // must revoke the just-minted server token instead of orphaning it.
    private val cancelled = AtomicBoolean(false)

    // Survives process death (rotation is handled by the manifest's
    // configChanges, so in-flight threads are simply re-derived by the
    // initial path on recreation rather than preserved).
    private var selectedIndex = 0
    private var busy = false
    private var blocked = false
    private var blockedMessageRes = R.string.widget_config_no_session

    // Set only by the Open-App button: the first onResume (right after
    // onCreate) is a no-op, a later one after a trip into the app while
    // blocked re-runs the init path.
    private var resumedOnce = false

    private lateinit var status: TextView
    private lateinit var progress: ProgressBar
    private lateinit var portfolioLabel: TextView
    private lateinit var spinner: Spinner
    private lateinit var connect: Button
    private lateinit var retry: Button
    private lateinit var openApp: Button

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // Cancel first: if anything below returns early or the user backs
        // out, the launcher must not place a half-configured widget.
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
            ComponentName(this, PortfolioWidgetProvider::class.java)
        ) {
            finish()
            return
        }

        setContentView(R.layout.activity_widget_config)
        status = findViewById(R.id.config_status)
        progress = findViewById(R.id.config_progress)
        portfolioLabel = findViewById(R.id.config_portfolio_label)
        spinner = findViewById(R.id.config_portfolio)
        connect = findViewById(R.id.config_connect)
        retry = findViewById(R.id.config_retry)
        openApp = findViewById(R.id.config_open_app)

        spinner.onItemSelectedListener =
            object : AdapterView.OnItemSelectedListener {
                override fun onItemSelected(
                    parent: AdapterView<*>?,
                    view: View?,
                    position: Int,
                    id: Long,
                ) {
                    selectedIndex = position
                    describeSelectedPortfolio(position)
                }

                override fun onNothingSelected(parent: AdapterView<*>?) {
                    // No selection to describe; the next load restores one.
                }
            }

        connect.setOnClickListener { connectWidget() }
        retry.setOnClickListener { loadPortfolios() }
        openApp.setOnClickListener {
            // Suspend onto the app instead of finishing: backing out here
            // would cancel the widget placement the user is trying to fix.
            resumedOnce = true
            startActivity(Intent(this, MainActivity::class.java))
        }

        savedInstanceState?.let { saved ->
            selectedIndex = saved.getInt(KEY_SELECTED_INDEX, 0)
            busy = saved.getBoolean(KEY_BUSY, false)
            blocked = saved.getBoolean(KEY_BLOCKED, false)
            blockedMessageRes = saved.getInt(
                KEY_BLOCKED_MESSAGE, R.string.widget_config_no_session)
        }

        if (initialize()) {
            loadPortfolios()
        }
    }

    override fun onResume() {
        super.onResume()
        // First resume (fresh create) is a no-op. After a trip into the
        // app via Open Portfoliarr, re-read the server/session the user may
        // just have fixed: success clears any blocked/failed UI and lists
        // portfolios, failure shows the blocked state.
        if (resumedOnce) {
            resumedOnce = false
            if (initialize()) {
                loadPortfolios()
            }
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putInt(KEY_SELECTED_INDEX, selectedIndex)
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
     * state is cleared (progress/open-app hidden) and true is returned;
     * on failure [showBlocked] paints the reason and false is returned.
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
        busy = false
        progress.visibility = View.GONE
        openApp.visibility = View.GONE
        return true
    }

    private fun showBlocked(messageRes: Int) {
        blocked = true
        blockedMessageRes = messageRes
        busy = false
        progress.visibility = View.GONE
        status.setText(messageRes)
        portfolioLabel.visibility = View.GONE
        spinner.visibility = View.GONE
        connect.visibility = View.GONE
        connect.isEnabled = false
        retry.visibility = View.GONE
        retry.isEnabled = false
        openApp.visibility = View.VISIBLE
        openApp.isEnabled = true
    }

    /**
     * The one busy switch for both async phases: progress shown, the
     * phase's status text set, and every action disabled so a tap cannot
     * start a second load/mint. The portfolio label is left unchanged.
     * Clearing it re-enables the actions; each caller then paints the
     * phase-specific outcome (retry/open-app visibility).
     */
    private fun setBusy(isBusy: Boolean, statusRes: Int? = null) {
        busy = isBusy
        progress.visibility = if (isBusy) View.VISIBLE else View.GONE
        if (statusRes != null) {
            status.setText(statusRes)
        }
        connect.isEnabled = !isBusy
        retry.isEnabled = !isBusy
        spinner.isEnabled = !isBusy
        openApp.isEnabled = !isBusy
    }

    /** Announce the current pick to accessibility services, by name. */
    private fun describeSelectedPortfolio(position: Int) {
        val name = portfolios.getOrNull(position)?.name ?: return
        spinner.contentDescription =
            getString(R.string.widget_config_portfolio_selected, name)
    }

    private fun loadPortfolios() {
        val url = serverUrl ?: return
        val cookie = cookieHeader ?: return
        retry.visibility = View.GONE
        setBusy(true, R.string.widget_config_loading)
        Thread {
            try {
                val loaded = WidgetApi.listPortfolios(url, cookie)
                runOnUiThread {
                    if (isFinishing || isDestroyed) return@runOnUiThread
                    portfolios = loaded
                    setBusy(false)
                    if (loaded.isEmpty()) {
                        status.setText(R.string.widget_config_empty)
                        portfolioLabel.visibility = View.GONE
                        spinner.visibility = View.GONE
                        connect.visibility = View.GONE
                        retry.visibility = View.VISIBLE
                        openApp.visibility = View.VISIBLE
                        return@runOnUiThread
                    }
                    status.setText(R.string.widget_config_explainer)
                    spinner.adapter = ArrayAdapter(
                        this,
                        android.R.layout.simple_spinner_item,
                        loaded.map { it.name },
                    ).apply {
                        setDropDownViewResource(
                            android.R.layout.simple_spinner_dropdown_item)
                    }
                    // Restore the pick the user (or a recreated screen)
                    // had, coerced to whatever the list now holds, and
                    // describe it immediately — the selection listener
                    // alone may not fire when the restored index is the
                    // adapter's initial one.
                    val restored = selectedIndex.coerceIn(0, loaded.lastIndex)
                    selectedIndex = restored
                    spinner.setSelection(restored)
                    describeSelectedPortfolio(restored)
                    portfolioLabel.visibility = View.VISIBLE
                    spinner.visibility = View.VISIBLE
                    spinner.isEnabled = !busy
                    connect.visibility = View.VISIBLE
                    connect.isEnabled = true
                    retry.visibility = View.GONE
                    openApp.visibility = View.GONE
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
                        showLoadFailed()
                    }
                }
            } catch (e: WidgetApi.ApiException) {
                runOnUiThread {
                    if (!isFinishing && !isDestroyed) {
                        showLoadFailed()
                    }
                }
            } catch (e: Exception) {
                // A malformed reply (e.g. an HTML login page JSON cannot
                // parse) is a failure, not a crash.
                runOnUiThread {
                    if (!isFinishing && !isDestroyed) {
                        showLoadFailed()
                    }
                }
            }
        }.start()
    }

    /** List-phase failure: retry is the way back; connect has nothing to mint yet. */
    private fun showLoadFailed() {
        setBusy(false)
        status.setText(R.string.widget_config_error)
        portfolioLabel.visibility = View.GONE
        spinner.visibility = View.GONE
        connect.visibility = View.GONE
        retry.visibility = View.VISIBLE
        openApp.visibility = View.VISIBLE
    }

    private fun connectWidget() {
        val url = serverUrl ?: return
        val cookie = cookieHeader ?: return
        val index = spinner.selectedItemPosition
        if (index !in portfolios.indices) return
        selectedIndex = index
        val portfolio = portfolios[index]

        // Replacing this widget's own previous token (if any) keeps the
        // server's per-user token cap from rejecting a reconnect.
        val replaceId = WidgetStore(this).tokenId(appWidgetId).takeIf { it > 0 }

        // Mint phase: spinner + connect stay on screen but disabled, and
        // retry stays hidden — retry here would only re-list portfolios.
        retry.visibility = View.GONE
        setBusy(true, R.string.widget_connecting)
        Thread {
            try {
                // A stale replace_token_id (revoked server-side, e.g. from
                // Preferences) answers 404: retry ONCE without it instead
                // of dead-ending the reconfigure. A 404 without a replace
                // id (unknown portfolio) still fails below.
                val created = try {
                    WidgetApi.createToken(url, cookie, portfolio.id, replaceId)
                } catch (e: WidgetApi.ApiException) {
                    if (e.code == 404 && replaceId != null) {
                        WidgetApi.createToken(url, cookie, portfolio.id, null)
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
                    created.portfolioName,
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
                        // Paint the cleared cache immediately as well: an
                        // already-running refresh is coalesced by KEEP, and
                        // its finally only renders the ids it captured, so
                        // without this the new widget could sit on its
                        // initial layout until the next periodic pass.
                        WidgetRenderer.render(this, appWidgetId)
                        PortfolioWidgetProvider.ensurePeriodic(this)
                        PortfolioWidgetProvider.refreshNow(this)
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
                // Same fail-safe as the list load: report, never crash.
                runOnUiThread {
                    if (!isFinishing && !isDestroyed) {
                        showConnectFailed(R.string.widget_config_error)
                    }
                }
            }
        }.start()
    }

    /**
     * Mint-phase failure: the portfolio list is still valid, so spinner
     * and connect come back enabled for another try and retry stays
     * hidden (it only re-lists). Open-App is offered alongside because
     * recovering from a token limit or a dead server starts in the app.
     */
    private fun showConnectFailed(messageRes: Int) {
        setBusy(false)
        status.setText(messageRes)
        retry.visibility = View.GONE
        connect.isEnabled = true
        spinner.isEnabled = !busy
        openApp.visibility = View.VISIBLE
    }

    private companion object {
        const val KEY_SELECTED_INDEX = "selectedIndex"
        const val KEY_BUSY = "busy"
        const val KEY_BLOCKED = "blocked"
        const val KEY_BLOCKED_MESSAGE = "blockedMessage"
    }
}
