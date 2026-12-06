package com.gremlin.app.local

import android.app.AlertDialog
import android.content.Context
import android.graphics.Typeface
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.ScrollView
import android.widget.TextView
import org.json.JSONObject
import java.io.File
import java.io.PrintWriter
import java.io.StringWriter
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * On-device Private Mode diagnostics, crash catcher (#189), prompt & token budget
 * inspector (#181, #185), 8GB speed benchmark (#190), Shared Lorebook CRUD (#192),
 * global cross-story search (#198), and Vault Health Check (#200).
 */
object PrivateDiagnostics {

    private const val CRASH_FILE = "private_crash.log"
    @Volatile private var crashInstalled = false

    fun installCrashLogger(ctx: Context) {
        if (crashInstalled) return
        crashInstalled = true
        val prev = Thread.getDefaultUncaughtExceptionHandler()
        val appCtx = ctx.applicationContext
        Thread.setDefaultUncaughtExceptionHandler { t, e ->
            try {
                val sw = StringWriter()
                e.printStackTrace(PrintWriter(sw))
                val ts = SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US).format(Date())
                val entry = "=== $ts (${t.name}) ===\n${sw.toString().take(2400)}\n\n"
                val f = File(appCtx.filesDir, CRASH_FILE)
                val existing = if (f.exists()) f.readText().takeLast(10_000) else ""
                f.writeText(existing + entry)
            } catch (_: Exception) {
            }
            prev?.uncaughtException(t, e)
        }
    }

    fun openCrashLogDialog(activity: PrivateChatActivity) {
        val f = File(activity.filesDir, CRASH_FILE)
        val txt = if (f.exists()) f.readText().trim().ifEmpty { "No local crash logs recorded." }
        else "No local crash logs recorded."
        val tv = TextView(activity).apply {
            text = txt
            textSize = 11.5f
            typeface = Typeface.MONOSPACE
            setTextIsSelectable(true)
            val p = (16 * activity.resources.displayMetrics.density).toInt()
            setPadding(p, p / 2, p, p / 2)
        }
        AlertDialog.Builder(activity)
            .setTitle("Local Private Crash Log")
            .setView(ScrollView(activity).apply { addView(tv) })
            .setPositiveButton("Close", null)
            .setNeutralButton("Clear log") { _, _ ->
                try { if (f.exists()) f.delete() } catch (_: Exception) {}
                activity.showToast("Crash log cleared")
            }
            .show()
    }

    fun openHealthCheckDialog(activity: PrivateChatActivity, api: PrivateApiClient, personaCount: Int, hasPin: Boolean) {
        val tv = TextView(activity).apply {
            text = "Running Vault & PC self-check..."
            textSize = 13f
            val p = (16 * activity.resources.displayMetrics.density).toInt()
            setPadding(p, p / 2, p, p / 2)
        }
        val dlg = AlertDialog.Builder(activity)
            .setTitle("Vault System Health Check")
            .setView(ScrollView(activity).apply { addView(tv) })
            .setPositiveButton("Close", null)
            .create()
        dlg.show()

        Thread {
            val localOk = buildString {
                appendLine("Phone Vault Checks:")
                appendLine("  • Server config present: ${if (api.hasServerConfig()) "OK" else "MISSING"}")
                appendLine("  • Vault PIN set: ${if (hasPin) "OK" else "NOT SET"}")
                appendLine("  • Saved girls in roster: $personaCount")
                appendLine()
            }
            val r = api.call("/private/health_check", "GET", null, readTimeoutMs = 8_000)
            val pcTxt = if (r != null && r.optBoolean("ok", false)) {
                buildString {
                    appendLine("PC Backend Checks:")
                    appendLine("  • Primary model: ${r.optString("primary_model")}")
                    appendLine("  • Default unfiltered: ${r.optString("unfiltered_model")} (${if (r.optBoolean("unfiltered_ready")) "READY" else "MISSING"})")
                    val um = r.optJSONArray("unfiltered_models")
                    if (um != null && um.length() > 0) {
                        for (i in 0 until um.length()) {
                            val o = um.optJSONObject(i) ?: continue
                            appendLine("    - ${o.optString("id")}: ${if (o.optBoolean("ready")) "READY" else "NOT READY"}")
                        }
                    }
                    appendLine("  • Saved stories dir writable: ${r.optBoolean("saved_writable")}")
                    appendLine("  • Memory files: ${r.optInt("memory_files")} · Lore cards: ${r.optInt("lore_cards")}")
                    appendLine("  • Active RAM sessions: ${r.optInt("active_sessions")}")
                    appendLine("  • Server rest-encryption: ${r.optBoolean("encrypt_at_rest")}")
                }
            } else {
                "PC Backend Checks:\n  • Offline / unreachable from phone right now."
            }
            activity.runOnUiThread {
                if (dlg.isShowing) tv.text = localOk + pcTxt
            }
        }.start()
    }

    fun openPromptInspectorDialog(activity: PrivateChatActivity, api: PrivateApiClient, activePersona: JSONObject?, draftMsg: String) {
        val d = activity.resources.displayMetrics.density
        val box = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            val p = (16 * d).toInt()
            setPadding(p, p / 2, p, p / 2)
        }
        val summary = TextView(activity).apply { text = "Inspecting live compiled prompt..."; textSize = 13f }
        val meter = ProgressBar(activity, null, android.R.attr.progressBarStyleHorizontal).apply {
            max = 100; progress = 0
        }
        val bodyTv = TextView(activity).apply {
            textSize = 11.5f
            typeface = Typeface.MONOSPACE
            setTextIsSelectable(true)
            setPadding(0, (8 * d).toInt(), 0, 0)
        }
        box.addView(summary)
        box.addView(meter)
        box.addView(ScrollView(activity).apply { addView(bodyTv) })

        val dlg = AlertDialog.Builder(activity)
            .setTitle("Prompt & Context Inspector")
            .setView(box)
            .setPositiveButton("Close", null)
            .create()
        dlg.show()

        Thread {
            val payload = JSONObject().apply {
                if (activePersona != null) put("persona", activePersona)
                put("message", draftMsg)
            }
            val r = api.call("/private/prompt_preview", "POST", payload, readTimeoutMs = 15_000)
            activity.runOnUiThread {
                if (!dlg.isShowing) return@runOnUiThread
                if (r == null || !r.optBoolean("ok", false)) {
                    summary.text = "Could not load prompt preview (server offline)."
                } else {
                    val pct = r.optInt("history_pct", 0).coerceIn(0, 100)
                    meter.progress = pct
                    summary.text = "History budget: $pct% (${r.optInt("history_chars")}/${r.optInt("max_history_chars")} chars) · " +
                        "System prompt: ${r.optInt("prompt_chars")} chars"
                    bodyTv.text = r.optString("system_prompt")
                }
            }
        }.start()
    }

    fun openBenchmarkDialog(activity: PrivateChatActivity, api: PrivateApiClient, activePersona: JSONObject?, unfiltered: Boolean) {
        val tv = TextView(activity).apply {
            text = "Running 15-token warm speed check on 8GB box..."
            textSize = 13f
            val p = (16 * activity.resources.displayMetrics.density).toInt()
            setPadding(p, p / 2, p, p / 2)
        }
        val dlg = AlertDialog.Builder(activity)
            .setTitle("8GB Speed Benchmark")
            .setView(tv)
            .setPositiveButton("Close", null)
            .create()
        dlg.show()

        Thread {
            val req = JSONObject().apply {
                put("unfiltered", unfiltered)
                if (activePersona != null) put("persona", activePersona)
            }
            val r = api.call("/private/benchmark", "POST", req, readTimeoutMs = 120_000)
            activity.runOnUiThread {
                if (!dlg.isShowing) return@runOnUiThread
                if (r == null || !r.optBoolean("ok", false)) {
                    tv.text = "Benchmark failed or timed out."
                } else {
                    tv.text = "Model: ${r.optString("model")}\n" +
                        "TTFT: ${r.optInt("ttft_ms")} ms · Total: ${r.optInt("elapsed_ms")} ms\n" +
                        "Speed: ${String.format(Locale.US, "%.1f", r.optDouble("tok_s"))} tok/s\n\n" +
                        "Sample: \"${r.optString("sample")}\""
                }
            }
        }.start()
    }

    fun openLoreManagerDialog(activity: PrivateChatActivity, api: PrivateApiClient, onPickLore: ((String) -> Unit)? = null) {
        val d = activity.resources.displayMetrics.density
        val box = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            val p = (16 * d).toInt()
            setPadding(p, p / 2, p, p / 2)
        }
        val listBox = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
        val statusTv = TextView(activity).apply { text = "Loading shared lore cards..."; textSize = 12f }
        box.addView(statusTv)
        box.addView(ScrollView(activity).apply { addView(listBox) })

        val dlg = AlertDialog.Builder(activity)
            .setTitle("Shared Universe Lorebook")
            .setView(box)
            .setPositiveButton("Close", null)
            .setNeutralButton("+ New Lore Card", null)
            .create()
        dlg.show()

        fun refresh() {
            Thread {
                val r = api.call("/private/lore", "GET", null, 15_000)
                val arr = r?.optJSONArray("lore")
                activity.runOnUiThread {
                    if (!dlg.isShowing) return@runOnUiThread
                    listBox.removeAllViews()
                    if (arr == null || arr.length() == 0) {
                        statusTv.text = "No shared lore cards yet. Tap + New Lore Card to add a recurring location, club, or backstory."
                        return@runOnUiThread
                    }
                    statusTv.text = "${arr.length()} shared lore cards (tap to attach/delete):"
                    for (i in 0 until arr.length()) {
                        val o = arr.getJSONObject(i)
                        val title = o.optString("title")
                        val details = o.optString("details")
                        val row = LinearLayout(activity).apply {
                            orientation = LinearLayout.HORIZONTAL
                            setPadding(0, (6 * d).toInt(), 0, (6 * d).toInt())
                        }
                        row.addView(TextView(activity).apply {
                            text = "• $title: $details"
                            textSize = 12.5f
                            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
                            setOnClickListener {
                                if (onPickLore != null) {
                                    onPickLore("$title: $details")
                                    dlg.dismiss()
                                }
                            }
                        })
                        row.addView(Button(activity).apply {
                            text = "Del"; isAllCaps = false; textSize = 11f
                            setOnClickListener {
                                Thread {
                                    api.call("/private/lore/delete", "POST", JSONObject().put("title", title), 10_000)
                                    refresh()
                                }.start()
                            }
                        })
                        listBox.addView(row)
                    }
                }
            }.start()
        }

        dlg.getButton(AlertDialog.BUTTON_NEUTRAL)?.setOnClickListener {
            val form = LinearLayout(activity).apply {
                orientation = LinearLayout.VERTICAL
                val p = (16 * d).toInt()
                setPadding(p, p / 2, p, p / 2)
            }
            val titleEt = EditText(activity).apply { hint = "Title (e.g. The Velvet Room)" }
            val detailsEt = EditText(activity).apply { hint = "Details shared across girls"; minLines = 2 }
            form.addView(titleEt); form.addView(detailsEt)
            AlertDialog.Builder(activity)
                .setTitle("New Lore Card")
                .setView(form)
                .setPositiveButton("Save") { _, _ ->
                    val t = titleEt.text.toString().trim()
                    val b = detailsEt.text.toString().trim()
                    if (t.isNotEmpty() && b.isNotEmpty()) {
                        Thread {
                            api.call("/private/lore", "POST", JSONObject().put("title", t).put("details", b), 10_000)
                            refresh()
                        }.start()
                    }
                }
                .setNegativeButton("Cancel", null)
                .show()
        }
        refresh()
    }

    fun openGlobalSearchDialog(activity: PrivateChatActivity, api: PrivateApiClient, onOpenStoryTitle: (String) -> Unit) {
        val d = activity.resources.displayMetrics.density
        val box = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            val p = (16 * d).toInt()
            setPadding(p, p / 2, p, p / 2)
        }
        val queryEt = EditText(activity).apply { hint = "Search phrase across saved stories..." }
        val goBtn = Button(activity).apply { text = "Search"; isAllCaps = false }
        val resultsBox = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
        box.addView(queryEt); box.addView(goBtn); box.addView(ScrollView(activity).apply { addView(resultsBox) })

        val dlg = AlertDialog.Builder(activity)
            .setTitle("Search Across Stories")
            .setView(box)
            .setPositiveButton("Close", null)
            .create()
        dlg.show()

        goBtn.setOnClickListener {
            val q = queryEt.text.toString().trim()
            if (q.length < 2) {
                activity.showToast("Enter at least 2 characters")
                return@setOnClickListener
            }
            resultsBox.removeAllViews()
            resultsBox.addView(TextView(activity).apply { text = "Searching..." })
            Thread {
                val enc = java.net.URLEncoder.encode(q, "UTF-8")
                val r = api.call("/private/search_all?q=$enc", "GET", null, 15_000)
                val hits = r?.optJSONArray("hits")
                activity.runOnUiThread {
                    if (!dlg.isShowing) return@runOnUiThread
                    resultsBox.removeAllViews()
                    if (hits == null || hits.length() == 0) {
                        resultsBox.addView(TextView(activity).apply {
                            text = "No matches found (note: passphrase-locked stories stay excluded)."
                            textSize = 12f
                        })
                        return@runOnUiThread
                    }
                    for (i in 0 until hits.length()) {
                        val h = hits.getJSONObject(i)
                        val title = h.optString("title")
                        val turn = h.optInt("turn")
                        val snip = h.optString("snippet")
                        resultsBox.addView(TextView(activity).apply {
                            text = "• $title (Turn $turn): ...$snip..."
                            textSize = 12.5f
                            setPadding(0, (6 * d).toInt(), 0, (6 * d).toInt())
                            setOnClickListener {
                                dlg.dismiss()
                                onOpenStoryTitle(title)
                            }
                        })
                    }
                }
            }.start()
        }
    }
}
