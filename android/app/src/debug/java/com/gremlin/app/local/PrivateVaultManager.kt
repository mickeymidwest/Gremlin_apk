package com.gremlin.app.local

import android.app.AlertDialog
import android.content.ComponentName
import android.content.Context
import android.content.SharedPreferences
import android.content.pm.PackageManager
import android.os.Build
import android.text.InputType
import android.view.KeyEvent
import android.view.View
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.SeekBar
import android.widget.TextView
import com.gremlin.app.R
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/**
 * Coordinates the Vault settings, Privacy/Security controls, Appearance/Reading prefs,
 * Memory Editor, Branch Tree, Script Beat Editor, Orphan Photo Cleaner, and Saved
 * Novel Reader + Multi-Format Export (#7-9, #13, #19, #23, #31-39, #43, #45-47, #50, #81-90).
 */
class PrivateVaultManager(
    private val activity: PrivateChatActivity,
    private val store: SharedPreferences,
    private val api: PrivateApiClient
) {

    fun openAppearanceDialog(onRefreshUi: () -> Unit) {
        val fonts = arrayOf("Clean Sans", "Serif Novel", "Typewriter Mono")
        val fontKeys = arrayOf("sans", "serif", "mono")
        val curFont = fontKeys.indexOf(store.getString("font_family", "sans")).coerceAtLeast(0)
        val curSize = store.getInt("font_size_sp", 16).coerceIn(13, 20)
        val curCompact = store.getBoolean("compact_bubbles", false)
        val curSmart = store.getBoolean("smart_typography", true)
        val curAlpha = (store.getFloat("backdrop_alpha", 0.22f).coerceIn(0f, 0.55f) * 100).toInt()
        val curBlur = store.getInt("backdrop_blur", 0).coerceIn(0, 24)
        val gravs = arrayOf("Top (faces)", "Center", "Bottom")
        val gravKeys = arrayOf("top", "center", "bottom")
        val curGrav = gravKeys.indexOf(store.getString("backdrop_gravity", "center")).coerceAtLeast(0)
        val curVignette = store.getBoolean("backdrop_vignette", false)
        val curCycle = store.getInt("backdrop_cycle_turns", 0)
        val curPerfHud = store.getBoolean("show_perf_hud", false)
        val curAmoled = store.getBoolean("amoled_black", false)
        val layouts = arrayOf("Classic chat bubbles", "Screenplay script mode", "Novel / Journal column")
        val layoutKeys = arrayOf("bubble", "script", "journal")
        val curLayout = layoutKeys.indexOf(store.getString("reading_layout", "bubble")).coerceAtLeast(0)
        val curDimmer = store.getBoolean("backdrop_dimmer", true)
        val curMotion = store.getBoolean("backdrop_motion", false)
        val curHaptics = store.getBoolean("haptics_enabled", true)
        val curInlineStrip = store.getBoolean("inline_vault_strip", false)
        val curStealth = store.getBoolean("offline_stealth", false)
        val curSlowReveal = store.getBoolean("slow_reveal_reader", false)

        val d = activity.resources.displayMetrics.density
        val box = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            val p = (16 * d).toInt()
            setPadding(p, p / 2, p, p / 2)
        }
        fun lbl(s: String) = TextView(activity).apply {
            text = s; textSize = 13f; setTextColor(activity.getColor(R.color.pv_text))
            setPadding(0, (8 * d).toInt(), 0, (2 * d).toInt())
        }

        val sizeLabel = lbl("Bubble text size: ${curSize}sp")
        val sizeSeek = SeekBar(activity).apply {
            max = 7; progress = curSize - 13
            setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
                override fun onProgressChanged(sb: SeekBar?, p: Int, f: Boolean) { sizeLabel.text = "Bubble text size: ${p + 13}sp" }
                override fun onStartTrackingTouch(sb: SeekBar?) {}
                override fun onStopTrackingTouch(sb: SeekBar?) {}
            })
        }

        val fontSelIdx = intArrayOf(curFont)
        val fontBtn = android.widget.Button(activity).apply {
            isAllCaps = false
            text = "Font: ${fonts[curFont]}"
            setOnClickListener {
                AlertDialog.Builder(activity).setTitle("Reading font")
                    .setSingleChoiceItems(fonts, fontSelIdx[0]) { dlg, w ->
                        fontSelIdx[0] = w
                        text = "Font: ${fonts[w]}"
                        dlg.dismiss()
                    }.show()
            }
        }

        val gravSelIdx = intArrayOf(curGrav)
        val gravBtn = android.widget.Button(activity).apply {
            isAllCaps = false
            text = "Backdrop framing: ${gravs[curGrav]}"
            setOnClickListener {
                AlertDialog.Builder(activity).setTitle("Backdrop focal crop")
                    .setSingleChoiceItems(gravs, gravSelIdx[0]) { dlg, w ->
                        gravSelIdx[0] = w
                        text = "Backdrop framing: ${gravs[w]}"
                        dlg.dismiss()
                    }.show()
            }
        }

        val alphaLabel = lbl("Backdrop opacity: $curAlpha%")
        val alphaSeek = SeekBar(activity).apply {
            max = 55; progress = curAlpha
            setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
                override fun onProgressChanged(sb: SeekBar?, p: Int, f: Boolean) { alphaLabel.text = "Backdrop opacity: $p%" }
                override fun onStartTrackingTouch(sb: SeekBar?) {}
                override fun onStopTrackingTouch(sb: SeekBar?) {}
            })
        }

        val blurLabel = lbl("Backdrop blur radius: ${curBlur}px" + if (Build.VERSION.SDK_INT < 31) " (Android 12+)" else "")
        val blurSeek = SeekBar(activity).apply {
            max = 24; progress = curBlur
            setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
                override fun onProgressChanged(sb: SeekBar?, p: Int, f: Boolean) { blurLabel.text = "Backdrop blur radius: ${p}px" }
                override fun onStartTrackingTouch(sb: SeekBar?) {}
                override fun onStopTrackingTouch(sb: SeekBar?) {}
            })
        }

        val cycleOpts = arrayOf("Off", "Every 5 turns", "Every 10 turns")
        val cycleVals = intArrayOf(0, 5, 10)
        val cycleIdx = intArrayOf(cycleVals.indexOf(curCycle).coerceAtLeast(0))
        val cycleBtn = android.widget.Button(activity).apply {
            isAllCaps = false
            text = "Auto-cycle gallery backdrop: ${cycleOpts[cycleIdx[0]]}"
            setOnClickListener {
                AlertDialog.Builder(activity).setTitle("Auto-cycle backdrop")
                    .setSingleChoiceItems(cycleOpts, cycleIdx[0]) { dlg, w ->
                        cycleIdx[0] = w
                        text = "Auto-cycle gallery backdrop: ${cycleOpts[w]}"
                        dlg.dismiss()
                    }.show()
            }
        }

        val layoutIdx = intArrayOf(curLayout)
        val layoutBtn = android.widget.Button(activity).apply {
            isAllCaps = false
            text = "Reading layout: ${layouts[curLayout]}"
            setOnClickListener {
                AlertDialog.Builder(activity).setTitle("Reading layout")
                    .setSingleChoiceItems(layouts, layoutIdx[0]) { dlg, w ->
                        layoutIdx[0] = w
                        text = "Reading layout: ${layouts[w]}"
                        dlg.dismiss()
                    }.show()
            }
        }

        val compactCb = CheckBox(activity).apply { text = "Compact bubble spacing"; isChecked = curCompact }
        val smartCb = CheckBox(activity).apply { text = "Smart quotes & em-dash typography"; isChecked = curSmart }
        val amoledCb = CheckBox(activity).apply { text = "AMOLED pure black theme"; isChecked = curAmoled }
        val vigCb = CheckBox(activity).apply { text = "Dark vignette edge framing"; isChecked = curVignette }
        val dimmerCb = CheckBox(activity).apply { text = "Backdrop contrast gradient scrim"; isChecked = curDimmer }
        val motionCb = CheckBox(activity).apply { text = "Subtle Ken-Burns backdrop drift"; isChecked = curMotion }
        val inlineStripCb = CheckBox(activity).apply { text = "Inline Vault Quick-Strip above input"; isChecked = curInlineStrip }
        val slowRevCb = CheckBox(activity).apply { text = "Slow-Reveal Novel pace mode"; isChecked = curSlowReveal }
        val hapticsCb = CheckBox(activity).apply { text = "Subtle haptic tick on replies & chapters"; isChecked = curHaptics }
        val perfCb = CheckBox(activity).apply { text = "Show tok/s & TTFT speed HUD"; isChecked = curPerfHud }
        val stealthCb = CheckBox(activity).apply { text = "Send-Only Offline Stealth Mode (block PC calls)"; isChecked = curStealth }

        box.apply {
            addView(fontBtn); addView(layoutBtn); addView(sizeLabel); addView(sizeSeek)
            addView(amoledCb); addView(compactCb); addView(smartCb)
            addView(alphaLabel); addView(alphaSeek)
            addView(blurLabel); addView(blurSeek)
            addView(gravBtn); addView(cycleBtn)
            addView(vigCb); addView(dimmerCb); addView(motionCb)
            addView(inlineStripCb); addView(slowRevCb); addView(hapticsCb); addView(perfCb); addView(stealthCb)
        }
        AlertDialog.Builder(activity)
            .setTitle("Reading & backdrop style")
            .setView(ScrollView(activity).apply { addView(box) })
            .setPositiveButton("Apply") { _, _ ->
                store.edit()
                    .putString("font_family", fontKeys[fontSelIdx[0]])
                    .putString("reading_layout", layoutKeys[layoutIdx[0]])
                    .putInt("font_size_sp", sizeSeek.progress + 13)
                    .putBoolean("amoled_black", amoledCb.isChecked)
                    .putBoolean("compact_bubbles", compactCb.isChecked)
                    .putBoolean("smart_typography", smartCb.isChecked)
                    .putFloat("backdrop_alpha", (alphaSeek.progress / 100f).coerceIn(0f, 0.55f))
                    .putInt("backdrop_blur", blurSeek.progress)
                    .putString("backdrop_gravity", gravKeys[gravSelIdx[0]])
                    .putInt("backdrop_cycle_turns", cycleVals[cycleIdx[0]])
                    .putBoolean("backdrop_vignette", vigCb.isChecked)
                    .putBoolean("backdrop_dimmer", dimmerCb.isChecked)
                    .putBoolean("backdrop_motion", motionCb.isChecked)
                    .putBoolean("inline_vault_strip", inlineStripCb.isChecked)
                    .putBoolean("slow_reveal_reader", slowRevCb.isChecked)
                    .putBoolean("haptics_enabled", hapticsCb.isChecked)
                    .putBoolean("show_perf_hud", perfCb.isChecked)
                    .putBoolean("offline_stealth", stealthCb.isChecked)
                    .apply()
                api.offlineStealthMode = stealthCb.isChecked
                onRefreshUi()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    fun openSecurityDialog(
        hasPin: Boolean,
        onPinChanged: () -> Unit,
        onParanoidChanged: () -> Unit,
        onStatus: (String) -> Unit
    ) {
        val timeouts = arrayOf(
            "Immediate (0s)", "30 seconds", "2 minutes (default)", "5 minutes",
            "10 minutes", "20 minutes", "30 minutes", "60 minutes", "Never (manual lock only)"
        )
        val timeoutVals = longArrayOf(
            0L, 30_000L, 120_000L, 300_000L,
            600_000L, 1_200_000L, 1_800_000L, 3_600_000L, -1L
        )
        val curTimeout = store.getLong("auto_lock_timeout_ms", 120_000L)
        val tLabel = when {
            curTimeout < 0L -> "Never"
            curTimeout == 0L -> "Immediate"
            curTimeout <= 45_000L -> "${curTimeout / 1000L}s"
            else -> "${curTimeout / 60_000L}m"
        }
        val paranoid = store.getBoolean("paranoid_mode", false)
        val wipeRecents = store.getBoolean("wipe_on_task_removed", false)
        val shakeModes = arrayOf("Off", "Normal", "Sensitive")
        val curShake = store.getInt("shake_hide_level", 0).coerceIn(0, 2)
        val curFlip = store.getBoolean("flip_to_lock", false)
        val hasWipe = PrivateCryptoVault.hasWipePin(store)
        val dualWordSet = !store.getString("dual_unlock_word", null).isNullOrEmpty()
        val decoySet = !store.getString("decoy_pin_hash", null).isNullOrEmpty()

        val items = arrayOf(
            if (hasPin) "Change / Remove PIN lock" else "Set Private PIN lock",
            if (decoySet) "Change / Clear Decoy PIN (Notes screen)" else "Set Decoy PIN (opens harmless Notes screen)",
            if (dualWordSet) "Change / Clear Dual-Factor Unlock Word" else "Set Dual-Factor Unlock Word (after PIN)",
            if (hasWipe) "Change / Clear Panic Wipe PIN" else "Set Panic Wipe PIN (self-destructs vault)",
            "Background auto-lock delay ($tLabel)",
            "Paranoid RAM-only mode (${if (paranoid) "ON" else "OFF"})",
            "Auto-wipe when swiped from Recents (${if (wipeRecents) "ON" else "OFF"})",
            "Shake phone to lock immediately (${shakeModes[curShake]})",
            "Face-down flip to lock (${if (curFlip) "ON" else "OFF"})",
            "Unlock audit log (last 20 attempts)",
            "Server idle purge & disk encryption settings",
            "Discreet shortcut label (Notes vs Default)"
        )

        AlertDialog.Builder(activity)
            .setTitle("Privacy, Discretion & Lock")
            .setItems(items) { _, which ->
                when (which) {
                    0 -> promptSetPin("lock_pin_hash", "Set 4+ digit PIN", onPinChanged, onStatus)
                    1 -> promptSetPin("decoy_pin_hash", "Set Decoy PIN (opens fake Notes)", onPinChanged, onStatus)
                    2 -> promptSetWord(onStatus)
                    3 -> promptSetWipePin(onStatus)
                    4 -> AlertDialog.Builder(activity).setTitle("Background auto-lock delay")
                        .setItems(timeouts) { _, w ->
                            store.edit().putLong("auto_lock_timeout_ms", timeoutVals[w]).apply()
                            onStatus("Auto-lock set to ${timeouts[w]}.")
                        }.show()
                    5 -> {
                        val next = !paranoid
                        store.edit().putBoolean("paranoid_mode", next).apply()
                        onParanoidChanged()
                        onStatus(if (next) "Paranoid RAM-only mode ON — disk controls hidden." else "Paranoid mode OFF.")
                    }
                    6 -> {
                        val next = !wipeRecents
                        store.edit().putBoolean("wipe_on_task_removed", next).apply()
                        onStatus(if (next) "Will auto-wipe desktop & screen on swipe-away." else "Task-remove auto-wipe OFF.")
                    }
                    7 -> AlertDialog.Builder(activity).setTitle("Shake-to-lock sensitivity")
                        .setItems(shakeModes) { _, w ->
                            store.edit().putInt("shake_hide_level", w).apply()
                            onParanoidChanged()
                            onStatus("Shake-to-lock: ${shakeModes[w]}.")
                        }.show()
                    8 -> {
                        val next = !curFlip
                        store.edit().putBoolean("flip_to_lock", next).apply()
                        onParanoidChanged()
                        onStatus(if (next) "Face-down flip lock ON." else "Face-down flip lock OFF.")
                    }
                    9 -> showAuditLogDialog(onStatus)
                    10 -> openServerPrivacyConfig(onStatus)
                    11 -> promptAliasToggle(onStatus)
                }
            }
            .setNegativeButton("Close", null)
            .show()
    }

    fun openPrivateRulesEditorDialog(connPrefs: SharedPreferences, onStatus: (String) -> Unit) {
        val curTok = connPrefs.getString("admin_token", "").orEmpty().trim()
        if (curTok.isEmpty()) {
            val tokInput = EditText(activity).apply {
                hint = "Enter admin token (`magic admin-token`)"
                inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            }
            AlertDialog.Builder(activity)
                .setTitle("Admin Token Required")
                .setView(tokInput)
                .setPositiveButton("Continue") { _, _ ->
                    val entered = tokInput.text.toString().trim()
                    if (entered.isNotEmpty()) {
                        connPrefs.edit().putString("admin_token", entered).apply()
                        openPrivateRulesEditorDialog(connPrefs, onStatus)
                    }
                }
                .setNegativeButton("Cancel", null)
                .show()
            return
        }

        onStatus("Loading Private Rules YAML…")
        Thread {
            val res = api.callAdmin("/admin/private-rules", "GET", overrideAdminToken = curTok)
            activity.runOnUiThread {
                if (res.code == 401) {
                    val tokInput = EditText(activity).apply {
                        hint = "Update admin token (`magic admin-token`)"
                        inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
                    }
                    AlertDialog.Builder(activity)
                        .setTitle("Invalid Admin Token")
                        .setMessage(res.body?.optString("error").orEmpty().ifEmpty { "Admin token rejected (HTTP 401)." })
                        .setView(tokInput)
                        .setPositiveButton("Retry") { _, _ ->
                            val entered = tokInput.text.toString().trim()
                            if (entered.isNotEmpty()) {
                                connPrefs.edit().putString("admin_token", entered).apply()
                                openPrivateRulesEditorDialog(connPrefs, onStatus)
                            }
                        }
                        .setNegativeButton("Cancel", null)
                        .show()
                    return@runOnUiThread
                }
                if (res.code !in 200..299 || res.body == null) {
                    val msg = res.body?.optString("error").orEmpty().ifEmpty { res.raw.ifEmpty { "HTTP ${res.code}" } }
                    android.widget.Toast.makeText(activity, "Load failed: $msg", android.widget.Toast.LENGTH_LONG).show()
                    onStatus("Couldn't load Private Rules: $msg")
                    return@runOnUiThread
                }
                showYamlRulesEditorDialog(
                    connPrefs = connPrefs,
                    adminToken = curTok,
                    initialYaml = res.body.optString("yaml", ""),
                    hasBackup = res.body.optBoolean("has_backup", false),
                    onStatus = onStatus
                )
                onStatus("Loaded Private Rules YAML.")
            }
        }.start()
    }

    private fun showYamlRulesEditorDialog(
        connPrefs: SharedPreferences,
        adminToken: String,
        initialYaml: String,
        hasBackup: Boolean,
        onStatus: (String) -> Unit
    ) {
        val d = activity.resources.displayMetrics.density
        val wrap = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            val p = (12 * d).toInt()
            setPadding(p, (8 * d).toInt(), p, (4 * d).toInt())
        }
        val errorBanner = TextView(activity).apply {
            visibility = View.GONE
            setTextColor(0xFFFFFFFF.toInt())
            setBackgroundColor(0xFFB3261E.toInt())
            val ep = (10 * d).toInt()
            setPadding(ep, ep, ep, ep)
            textSize = 12f
        }
        val yamlEt = EditText(activity).apply {
            typeface = android.graphics.Typeface.MONOSPACE
            textSize = 12f
            setTextColor(activity.getColor(R.color.pv_text))
            setBackgroundColor(0xFF14161D.toInt())
            val ep = (10 * d).toInt()
            setPadding(ep, ep, ep, ep)
            gravity = android.view.Gravity.TOP or android.view.Gravity.START
            inputType = InputType.TYPE_CLASS_TEXT or
                InputType.TYPE_TEXT_FLAG_MULTI_LINE or
                InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
            privateImeOptions = "nm"
            setHorizontallyScrolling(true)
            minLines = 14
            setText(initialYaml)
        }
        val hScroll = android.widget.HorizontalScrollView(activity).apply {
            isFillViewport = true
            addView(yamlEt)
        }
        val vScroll = ScrollView(activity).apply {
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                (380 * d).toInt()
            )
            addView(hScroll)
        }
        wrap.addView(errorBanner)
        wrap.addView(vScroll)

        val dlg = AlertDialog.Builder(activity)
            .setTitle("Private Rules (YAML)")
            .setView(wrap)
            .setPositiveButton("Save & Hot-Reload", null)
            .setNeutralButton("Restore Previous", null)
            .setNegativeButton("Close", null)
            .create()

        dlg.setOnShowListener {
            val saveBtn = dlg.getButton(AlertDialog.BUTTON_POSITIVE)
            val restoreBtn = dlg.getButton(AlertDialog.BUTTON_NEUTRAL)
            restoreBtn.isEnabled = hasBackup

            saveBtn.setOnClickListener {
                errorBanner.visibility = View.GONE
                saveBtn.isEnabled = false
                val cleanedYaml = PrivateBubbleFormatter.normalizeYamlSmartQuotes(yamlEt.text.toString())
                if (cleanedYaml != yamlEt.text.toString()) {
                    yamlEt.setText(cleanedYaml)
                }
                Thread {
                    val putRes = api.callAdmin(
                        "/admin/private-rules",
                        "PUT",
                        JSONObject().put("yaml", cleanedYaml),
                        overrideAdminToken = adminToken
                    )
                    activity.runOnUiThread {
                        saveBtn.isEnabled = true
                        if (putRes.code in 200..299) {
                            restoreBtn.isEnabled = putRes.body?.optBoolean("has_backup", true) ?: true
                            errorBanner.visibility = View.GONE
                            android.widget.Toast.makeText(
                                activity,
                                "Private rules saved & hot-reloaded.",
                                android.widget.Toast.LENGTH_SHORT
                            ).show()
                            onStatus("Private rules hot-reloaded cleanly.")
                        } else {
                            val errMsg = putRes.body?.optString("error").orEmpty()
                                .ifEmpty { putRes.raw.ifEmpty { "Validation failed (HTTP ${putRes.code})" } }
                            errorBanner.text = errMsg
                            errorBanner.visibility = View.VISIBLE
                            onStatus("Private rules rejected (edits preserved).")
                        }
                    }
                }.start()
            }

            restoreBtn.setOnClickListener {
                AlertDialog.Builder(activity)
                    .setTitle("Restore Previous Backup?")
                    .setMessage("Roll back local_plugins/private_rules.yaml to private_rules.yaml.bak and hot-reload in place?")
                    .setPositiveButton("Restore") { _, _ ->
                        errorBanner.visibility = View.GONE
                        restoreBtn.isEnabled = false
                        Thread {
                            val postRes = api.callAdmin(
                                "/admin/private-rules/restore",
                                "POST",
                                JSONObject(),
                                overrideAdminToken = adminToken
                            )
                            activity.runOnUiThread {
                                restoreBtn.isEnabled = true
                                if (postRes.code in 200..299 && postRes.body != null) {
                                    val restoredYaml = postRes.body.optString("yaml", "")
                                    if (restoredYaml.isNotEmpty()) {
                                        yamlEt.setText(restoredYaml)
                                    }
                                    android.widget.Toast.makeText(
                                        activity,
                                        "Restored previous backup & hot-reloaded.",
                                        android.widget.Toast.LENGTH_SHORT
                                    ).show()
                                    onStatus("Restored private_rules.yaml.bak cleanly.")
                                } else {
                                    val errMsg = postRes.body?.optString("error").orEmpty()
                                        .ifEmpty { postRes.raw.ifEmpty { "Restore failed (HTTP ${postRes.code})" } }
                                    errorBanner.text = errMsg
                                    errorBanner.visibility = View.VISIBLE
                                }
                            }
                        }.start()
                    }
                    .setNegativeButton("Cancel", null)
                    .show()
            }
        }
        dlg.show()
    }

    private fun promptSetWord(onStatus: (String) -> Unit) {
        val et = EditText(activity).apply {
            hint = "Secret word asked after PIN (blank to clear)"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
        }
        AlertDialog.Builder(activity).setTitle("Dual-Factor Unlock Word")
            .setView(et)
            .setPositiveButton("Save") { _, _ ->
                val raw = et.text.toString().trim()
                if (raw.isEmpty()) {
                    store.edit().remove("dual_unlock_word").apply()
                    onStatus("Dual-factor word cleared.")
                } else {
                    store.edit().putString("dual_unlock_word", PrivateCryptoVault.hashPin(raw)).apply()
                    onStatus("Dual-factor unlock word active.")
                }
            }
            .setNegativeButton("Cancel", null).show()
    }

    private fun promptSetWipePin(onStatus: (String) -> Unit) {
        val et = EditText(activity).apply {
            hint = "Emergency wipe PIN (wipes local vault & pics!)"
            inputType = InputType.TYPE_CLASS_NUMBER or InputType.TYPE_NUMBER_VARIATION_PASSWORD
        }
        AlertDialog.Builder(activity).setTitle("Panic Self-Destruct PIN")
            .setView(et)
            .setPositiveButton("Save") { _, _ ->
                val raw = et.text.toString().trim()
                PrivateCryptoVault.setWipePin(store, raw)
                onStatus(if (raw.isEmpty()) "Panic wipe PIN cleared." else "Panic wipe PIN armed.")
            }
            .setNegativeButton("Cancel", null).show()
    }

    private fun showAuditLogDialog(onStatus: (String) -> Unit) {
        val log = PrivateCryptoVault.getAuditLog(store)
        val txt = if (log.isEmpty()) "No unlock attempts logged yet." else log.joinToString("\n")
        AlertDialog.Builder(activity)
            .setTitle("Unlock Audit Log")
            .setMessage(txt)
            .setPositiveButton("Close", null)
            .setNeutralButton("Clear log") { _, _ ->
                PrivateCryptoVault.clearAuditLog(store)
                onStatus("Audit log cleared.")
            }.show()
    }

    private fun promptSetPin(prefKey: String, title: String, onDone: () -> Unit, onStatus: (String) -> Unit) {
        val et = EditText(activity).apply {
            hint = "Enter 4+ digits (leave blank to clear)"
            inputType = InputType.TYPE_CLASS_NUMBER or InputType.TYPE_NUMBER_VARIATION_PASSWORD
        }
        AlertDialog.Builder(activity)
            .setTitle(title)
            .setView(et)
            .setPositiveButton("Save") { _, _ ->
                val raw = et.text.toString().trim()
                if (raw.isEmpty()) {
                    store.edit().remove(prefKey).apply()
                    onStatus("PIN removed.")
                } else if (raw.length < 4) {
                    onStatus("Use at least 4 digits.")
                } else {
                    store.edit().putString(prefKey, PrivateCryptoVault.hashPin(raw)).apply()
                    onStatus("PIN saved.")
                }
                onDone()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun openServerPrivacyConfig(onStatus: (String) -> Unit) {
        Thread {
            val cur = api.call("/private/config", "GET", null)
            activity.runOnUiThread {
                val curSec = cur?.optInt("idle_seconds", 7200) ?: 7200
                val curEnc = cur?.optBoolean("encrypt_at_rest", false) ?: false
                val opts = arrayOf("15 minutes (900s)", "1 hour", "2 hours", "4 hours",
                    if (curEnc) "Turn OFF server at-rest encryption" else "Turn ON server at-rest encryption (HMAC+XOR)")
                val secs = intArrayOf(900, 3600, 7200, 14400)
                AlertDialog.Builder(activity)
                    .setTitle("Server Privacy (currently ${curSec / 60}m)")
                    .setItems(opts) { _, w ->
                        val body = JSONObject()
                        if (w < secs.size) body.put("idle_seconds", secs[w])
                        else body.put("encrypt_at_rest", !curEnc)
                        Thread {
                            val r = api.call("/private/config", "POST", body)
                            activity.runOnUiThread {
                                onStatus(if (r?.optBoolean("ok") == true) {
                                    "Server config updated: ${r.optInt("idle_seconds") / 60}m idle · enc=${r.optBoolean("encrypt_at_rest")}"
                                } else "Couldn't update server config.")
                            }
                        }.start()
                    }
                    .setNegativeButton("Close", null)
                    .show()
            }
        }.start()
    }

    private fun promptAliasToggle(onStatus: (String) -> Unit) {
        val pm = activity.packageManager
        val notesComp = ComponentName(activity.packageName, "com.gremlin.app.local.PrivateNotesAlias")
        val opts = arrayOf("Normal ('Private mode' inside Settings only)", "Enable 'Field Notes' launcher alias (requires discreet pin)")
        AlertDialog.Builder(activity)
            .setTitle("Discreet alias")
            .setItems(opts) { _, w ->
                try {
                    val state = if (w == 1) PackageManager.COMPONENT_ENABLED_STATE_ENABLED else PackageManager.COMPONENT_ENABLED_STATE_DISABLED
                    pm.setComponentEnabledSetting(notesComp, state, PackageManager.DONT_KILL_APP)
                    onStatus(if (w == 1) "Enabled discreet 'Field Notes' shortcut alias." else "Disabled extra launcher alias.")
                } catch (e: Exception) {
                    onStatus("Alias toggle skipped: ${e.message}")
                }
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    fun cleanOrphanPhotos(personas: JSONArray, onStatus: (String) -> Unit) {
        val referenced = HashSet<String>()
        for (i in 0 until personas.length()) {
            val p = personas.optJSONObject(i) ?: continue
            listOf(p, p.optJSONObject("second"), p.optJSONObject("third")).forEach { sub ->
                if (sub != null) {
                    sub.optString("picture").takeIf { it.isNotEmpty() }?.let(referenced::add)
                    sub.optString("backdrop_pic").takeIf { it.isNotEmpty() }?.let(referenced::add)
                    sub.optJSONArray("pics")?.let { arr ->
                        for (j in 0 until arr.length()) arr.optString(j).takeIf { it.isNotEmpty() }?.let(referenced::add)
                    }
                }
            }
        }
        val dir = File(activity.filesDir, "persona_pics")
        val files = dir.listFiles()?.filter { it.isFile && it.name != ".nomedia" }.orEmpty()
        val orphans = files.filter { it.absolutePath !in referenced }
        if (orphans.isEmpty()) {
            onStatus("Media vault clean — no orphan files found.")
            return
        }
        AlertDialog.Builder(activity)
            .setTitle("Orphan media files (${orphans.size})")
            .setMessage("Found ${orphans.size} unreferenced photo/GIF/clip file(s) in persona_pics/ (~${orphans.sumOf { it.length() } / 1024} KB). Remove them cleanly?")
            .setPositiveButton("Clean up") { _, _ ->
                var removed = 0
                orphans.forEach { if (it.delete()) removed++ }
                onStatus("Cleaned $removed unreferenced media file(s).")
            }
            .setNegativeButton("Keep", null)
            .show()
    }

    fun openMemoryEditor(personaName: String, onStatus: (String) -> Unit) {
        if (personaName.isEmpty()) { onStatus("Select a persona first."); return }
        Thread {
            val r = api.call("/private/memory?name=" + android.net.Uri.encode(personaName), "GET", null)
            activity.runOnUiThread {
                val factsArr = r?.optJSONArray("facts") ?: JSONArray()
                val hook = r?.optString("return_hook", "") ?: ""
                val nick = r?.optString("nickname", "") ?: ""
                val lines = (0 until factsArr.length()).map { factsArr.getString(it) }
                val etNick = EditText(activity).apply {
                    hint = "Your pet name / nickname (optional, e.g. Micks)"
                    setText(nick)
                }
                val etFacts = EditText(activity).apply {
                    minLines = 5
                    hint = "One remembered fact per line…"
                    setText(lines.joinToString("\n"))
                }
                val etHook = EditText(activity).apply {
                    hint = "Next-session callback hook"
                    setText(hook)
                }
                val box = LinearLayout(activity).apply {
                    orientation = LinearLayout.VERTICAL
                    val p = (16 * activity.resources.displayMetrics.density).toInt()
                    setPadding(p, p / 2, p, 0)
                    addView(TextView(activity).apply { text = "How she calls you (nickname)"; textSize = 12f; setTextColor(activity.getColor(R.color.pv_text_dim)) })
                    addView(etNick)
                    addView(TextView(activity).apply { text = "Facts (one per line — delete a line to forget it)"; textSize = 12f; setTextColor(activity.getColor(R.color.pv_text_dim)) })
                    addView(etFacts)
                    addView(TextView(activity).apply { text = "Return callback hook"; textSize = 12f; setTextColor(activity.getColor(R.color.pv_text_dim)) })
                    addView(etHook)
                }
                AlertDialog.Builder(activity)
                    .setTitle("Memories: $personaName")
                    .setView(ScrollView(activity).apply { addView(box) })
                    .setPositiveButton("Save") { _, _ ->
                        val editedFacts = etFacts.text.toString().lines().map { it.trim() }.filter { it.isNotEmpty() }
                        val body = JSONObject()
                            .put("name", personaName)
                            .put("nickname", etNick.text.toString().trim())
                            .put("facts", JSONArray(editedFacts))
                            .put("return_hook", etHook.text.toString().trim())
                        Thread {
                            val res = api.call("/private/memory", "POST", body)
                            activity.runOnUiThread {
                                onStatus(if (res?.optBoolean("ok") == true) "Updated ${editedFacts.size} memory fact(s)." else "Couldn't save memories.")
                            }
                        }.start()
                    }
                    .setNegativeButton("Close", null)
                    .show()
            }
        }.start()
    }

    fun showBranchTreeDialog(
        currentTurns: Int,
        branches: JSONArray,
        onSwitchBranch: (Int) -> Unit,
        onCheckpoints: () -> Unit
    ) {
        val treeText = buildString {
            append("● Active Timeline  (turns 0..$currentTurns)\n")
            for (i in 0 until branches.length()) {
                val b = branches.optJSONObject(i) ?: continue
                append("   └── Fork #${i + 1} at turn ${b.optInt("at")}  (${b.optInt("turns")} saved turns): ${b.optString("label")}\n")
            }
        }
        val items = ArrayList<String>()
        for (i in 0 until branches.length()) {
            val b = branches.optJSONObject(i) ?: continue
            items.add("Switch to Fork #${i + 1} (from turn ${b.optInt("at")}, ${b.optInt("turns")} turns)")
        }
        items.add("Restore 10-turn auto-checkpoint…")
        AlertDialog.Builder(activity)
            .setTitle("Branch Tree & Checkpoints")
            .setItems((listOf(treeText.trim()) + items).toTypedArray()) { _, which ->
                if (which == 0) return@setItems
                val idx = which - 1
                if (idx < branches.length()) onSwitchBranch(idx) else onCheckpoints()
            }
            .setNegativeButton("Close", null)
            .show()
    }

    fun showScriptBeatEditor(onMetaUpdated: (JSONObject) -> Unit, onStatus: (String) -> Unit) {
        val et = EditText(activity).apply {
            hint = "Put one beat per line to replace/reorder active beats, or tap Skip Beat."
            minLines = 5
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_MULTI_LINE or InputType.TYPE_TEXT_FLAG_CAP_SENTENCES
        }
        AlertDialog.Builder(activity)
            .setTitle("Story Script Beat Editor")
            .setView(et)
            .setPositiveButton("Skip to next beat") { _, _ ->
                Thread {
                    val r = api.call("/private/script/beat", "POST", JSONObject().put("action", "skip"))
                    activity.runOnUiThread {
                        if (r?.optBoolean("ok") == true) {
                            onMetaUpdated(r)
                            onStatus("Skipped to next script beat.")
                        } else onStatus("No active beat script.")
                    }
                }.start()
            }
            .setNeutralButton("Update beats") { _, _ ->
                val lines = et.text.toString().lines().map { it.trim() }.filter { it.isNotEmpty() }
                if (lines.isEmpty()) return@setNeutralButton
                Thread {
                    val r = api.call("/private/script/beat", "POST",
                        JSONObject().put("action", "update_beats").put("beats", JSONArray(lines)))
                    activity.runOnUiThread {
                        if (r?.optBoolean("ok") == true) {
                            onMetaUpdated(r)
                            onStatus("Updated ${lines.size} script beats.")
                        } else onStatus("Couldn't update script beats.")
                    }
                }.start()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private data class SavedBrowserEntry(
        val localId: String,
        val title: String,
        val personaName: String,
        val turns: Int,
        val sealed: Boolean,
        val savedAtMs: Long,
        val label: String
    )

    fun openSavedBrowser(
        personas: JSONArray,
        onResume: (title: String, storyPass: String, overridePersona: JSONObject?, localId: String) -> Unit,
        onExportFile: (ext: String, filename: String, bytes: ByteArray) -> Unit,
        onStatus: (String) -> Unit
    ) {
        val searchEt = EditText(activity).apply {
            hint = "Filter by title, girl's name, or tag (leave blank for all)…"
        }
        AlertDialog.Builder(activity)
            .setTitle("Saved stories")
            .setView(searchEt)
            .setPositiveButton("Browse") { _, _ ->
                val q = searchEt.text.toString().trim()
                val qs = if (q.isEmpty()) "" else "?q=" + android.net.Uri.encode(q)
                Thread {
                    val appItems = PrivateCryptoVault.listAppConversations(store, q)
                    val entries = ArrayList<SavedBrowserEntry>()
                    val entryIdxBySlug = HashMap<String, Int>()
                    for (ob in appItems) {
                        val title = ob.optCleanString("title").ifEmpty { continue }
                        val isSealed = ob.optBoolean("sealed", false)
                        val lockTag = if (isSealed) "🔒 " else ""
                        val pName = ob.optCleanString("persona_name")
                        val pNm = if (pName.isNotEmpty()) " · $pName" else ""
                        val turns = ob.optInt("turns", 0)
                        val savedAtMs = ob.optLong("saved_at", 0L)
                        val slug = ob.optCleanString("slug").ifEmpty { PrivateCryptoVault.conversationSlug(title) }
                        entryIdxBySlug[slug] = entries.size
                        entries.add(
                            SavedBrowserEntry(
                                localId = ob.optCleanString("id"),
                                title = title,
                                personaName = pName,
                                turns = turns,
                                sealed = isSealed,
                                savedAtMs = savedAtMs,
                                label = "$lockTag$title$pNm ($turns)"
                            )
                        )
                    }

                    val r = api.call("/private/saved$qs", "GET", null)
                    val arr = r?.optJSONArray("saved") ?: JSONArray()
                    for (i in 0 until arr.length()) {
                        val ob = arr.optJSONObject(i) ?: continue
                        val title = ob.optCleanString("title").ifEmpty { continue }
                        val slug = ob.optCleanString("slug").ifEmpty { PrivateCryptoVault.conversationSlug(title) }
                        val isSealed = ob.optBoolean("sealed", false)
                        val lockTag = if (isSealed) "🔒 " else ""
                        val pName = ob.optCleanString("persona_name")
                        val pNm = if (pName.isNotEmpty()) " · $pName" else ""
                        val turns = ob.optInt("turns", 0)
                        val rawSaved = ob.optDouble("saved", 0.0)
                        val serverSavedMs = if (rawSaved > 1e11) rawSaved.toLong() else (rawSaved * 1000.0).toLong()
                        val serverEntry = SavedBrowserEntry(
                            localId = "__server__",
                            title = title,
                            personaName = pName,
                            turns = turns,
                            sealed = isSealed,
                            savedAtMs = serverSavedMs,
                            label = "$lockTag$title$pNm ($turns)"
                        )
                        val existingIdx = entryIdxBySlug[slug]
                        if (existingIdx == null) {
                            entryIdxBySlug[slug] = entries.size
                            entries.add(serverEntry)
                        } else {
                            val existing = entries[existingIdx]
                            if (!isSealed && (turns > existing.turns || (turns == existing.turns && serverSavedMs > existing.savedAtMs + 5_000L))) {
                                entries[existingIdx] = serverEntry
                            }
                        }
                    }
                    activity.runOnUiThread {
                        if (entries.isEmpty()) { onStatus("No saved stories matched."); return@runOnUiThread }
                        val labels = entries.map { it.label }.toTypedArray()
                        AlertDialog.Builder(activity).setTitle("Saved stories (${entries.size})")
                            .setItems(labels) { _, which ->
                                val entry = entries[which]
                                if (entry.sealed) {
                                    val pwEt = EditText(activity).apply {
                                        hint = "Story passphrase"
                                        inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
                                    }
                                    AlertDialog.Builder(activity).setTitle("Unlock \"${entry.title}\"")
                                        .setView(pwEt)
                                        .setPositiveButton("Unlock") { _, _ ->
                                            chooseSavedAction(entry, pwEt.text.toString(), personas, onResume, onExportFile, onStatus)
                                        }.setNegativeButton("Cancel", null).show()
                                } else {
                                    chooseSavedAction(entry, "", personas, onResume, onExportFile, onStatus)
                                }
                            }
                            .setNegativeButton("Close", null).show()
                    }
                }.start()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun chooseSavedAction(
        entry: SavedBrowserEntry,
        storyPass: String,
        personas: JSONArray,
        onResume: (title: String, storyPass: String, overridePersona: JSONObject?, localId: String) -> Unit,
        onExportFile: (ext: String, filename: String, bytes: ByteArray) -> Unit,
        onStatus: (String) -> Unit
    ) {
        val choices = arrayOf(
            "Resume in chat",
            "Continue story with a different girl…",
            "Read in Novel Reader (Chapters, Vol-key & Export)",
            "Delete saved story"
        )
        AlertDialog.Builder(activity).setTitle(entry.label)
            .setItems(choices) { _, which ->
                when (which) {
                    0 -> onResume(entry.title, storyPass, null, entry.localId)
                    1 -> pickCastAndResume(entry, storyPass, personas, onResume)
                    2 -> openNovelReader(entry.title, storyPass, entry.localId, onExportFile, onStatus)
                    else -> AlertDialog.Builder(activity).setTitle("Delete saved story?")
                        .setMessage("\"${entry.label}\" will be permanently removed.")
                        .setPositiveButton("Delete") { _, _ ->
                            Thread {
                                val localTarget = if (entry.localId == "__server__" || entry.localId.isEmpty()) entry.title else entry.localId
                                val deletedLocal = PrivateCryptoVault.deleteAppConversation(
                                    store,
                                    localTarget
                                )
                                val r = api.call("/private/saved/delete", "POST", JSONObject().put("title", entry.title))
                                val ok = deletedLocal || (r?.optBoolean("ok") == true)
                                activity.runOnUiThread { onStatus(if (ok) "Deleted." else "Couldn't delete.") }
                            }.start()
                        }
                        .setNegativeButton("Cancel", null).show()
                }
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun pickCastAndResume(
        entry: SavedBrowserEntry,
        storyPass: String,
        personas: JSONArray,
        onResume: (title: String, storyPass: String, overridePersona: JSONObject?, localId: String) -> Unit
    ) {
        if (personas.length() == 0) return
        val names = (0 until personas.length()).map { personas.getJSONObject(it).optString("name", "Girl") }
        AlertDialog.Builder(activity)
            .setTitle("Pick companion for \"${entry.title}\"")
            .setItems(names.toTypedArray()) { _, which ->
                onResume(entry.title, storyPass, personas.getJSONObject(which), entry.localId)
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun openNovelReader(
        title: String,
        storyPass: String,
        localId: String,
        onExportFile: (ext: String, filename: String, bytes: ByteArray) -> Unit,
        onStatus: (String) -> Unit
    ) {
        Thread {
            var r: JSONObject? = null
            val loaded = if (localId == "__server__") {
                PrivateCryptoVault.LoadedAppConversation(PrivateCryptoVault.LoadStatus.NOT_FOUND)
            } else {
                val localKey = localId.ifEmpty { title }
                PrivateCryptoVault.loadAppConversation(store, localKey, storyPass)
            }
            when (loaded.status) {
                PrivateCryptoVault.LoadStatus.OK -> {
                    val rec = loaded.record!!
                    r = JSONObject()
                        .put("ok", true)
                        .put("title", rec.optCleanString("title", title))
                        .put("persona", rec.optJSONObject("persona") ?: JSONObject())
                        .put("chapters", rec.optJSONObject("meta")?.optJSONArray("chapters") ?: JSONArray())
                        .put("turns", rec.optJSONArray("turns") ?: JSONArray())
                }
                PrivateCryptoVault.LoadStatus.PASSPHRASE_REQUIRED,
                PrivateCryptoVault.LoadStatus.WRONG_PASSPHRASE -> {
                    r = JSONObject().put("ok", false).put("error", "Wrong passphrase.")
                }
                PrivateCryptoVault.LoadStatus.NOT_FOUND -> {
                    val req = JSONObject().put("title", title)
                    if (storyPass.isNotEmpty()) req.put("story_pass", storyPass)
                    r = api.call("/private/saved/read", "POST", req)
                }
            }
            activity.runOnUiThread {
                if (r?.optBoolean("ok") != true) {
                    onStatus(r?.optCleanString("error")?.ifEmpty { "Couldn't open story." } ?: "Couldn't open story.")
                    return@runOnUiThread
                }
                val turns = r.optJSONArray("turns") ?: JSONArray()
                val chapters = r.optJSONArray("chapters") ?: JSONArray()
                val pName = r.optJSONObject("persona")?.optString("name", "Her").orEmpty().ifEmpty { "Her" }
                val sb = StringBuilder()
                for (i in 0 until turns.length()) {
                    for (c in 0 until chapters.length()) {
                        val chObj = chapters.optJSONObject(c)
                        if (chObj != null && chObj.optInt("turn") == i + 1) {
                            sb.append("\n─── ").append(chObj.optString("title")).append(" ───\n\n")
                        }
                    }
                    val ob = turns.getJSONObject(i)
                    val u = ob.optString("user").trim()
                    val rep = ob.optString("reply").trim()
                    if (u.isNotEmpty()) sb.append("You: ").append(u).append("\n\n")
                    if (rep.isNotEmpty()) sb.append(pName).append(": ").append(rep).append("\n\n")
                }
                val fullStory = sb.toString().trim()
                val statsBadge = TextView(activity).apply {
                    text = PrivateBubbleFormatter.wordCountStats(fullStory) + "  ·  Vol+/- scrolls"
                    textSize = 11f
                    setTextColor(activity.getColor(R.color.pv_text_dim))
                    setPadding(0, 0, 0, 12)
                }
                val tv = TextView(activity).apply {
                    text = PrivateBubbleFormatter.formatStorySpan(
                        fullStory, activity.getColor(R.color.pv_text_dim),
                        activity.getColor(R.color.pv_text), listOf(pName to activity.getColor(R.color.pv_accent)),
                        smartTypography = store.getBoolean("smart_typography", true)
                    )
                    textSize = store.getInt("font_size_sp", 16).toFloat()
                    setTextColor(activity.getColor(R.color.pv_text))
                    setLineSpacing(0f, 1.32f)
                    setTextIsSelectable(true)
                }
                val wrap = LinearLayout(activity).apply {
                    orientation = LinearLayout.VERTICAL
                    val dp16 = (18 * activity.resources.displayMetrics.density).toInt()
                    setPadding(dp16, dp16, dp16, dp16)
                    addView(statsBadge); addView(tv)
                }
                val sv = ScrollView(activity).apply { addView(wrap) }
                val dlg = AlertDialog.Builder(activity)
                    .setTitle(r.optString("title", title))
                    .setView(sv)
                    .setPositiveButton("Export .txt/.md/.epub") { _, _ ->
                        val safe = title.replace(Regex("[^A-Za-z0-9_-]"), "_").ifEmpty { "story" }
                        AlertDialog.Builder(activity).setTitle("Choose export format")
                            .setItems(arrayOf("Plain Text (.txt)", "Markdown (.md)", "E-Book (.epub)")) { _, fmt ->
                                when (fmt) {
                                    0 -> onExportFile("text/plain", "$safe.txt", fullStory.toByteArray())
                                    1 -> onExportFile("text/markdown", "$safe.md", PrivateBubbleFormatter.formatMarkdownExport(title, pName, turns).toByteArray())
                                    else -> onExportFile("application/epub+zip", "$safe.epub", PrivateBubbleFormatter.buildMinimalEpub(title, pName, turns))
                                }
                            }.show()
                    }
                    .setNegativeButton("Close", null)
                    .create()
                // Volume-key scroll inside Novel Reader (#23)
                dlg.setOnKeyListener { _, keyCode, event ->
                    if (event.action == KeyEvent.ACTION_DOWN) {
                        val step = (activity.resources.displayMetrics.heightPixels * 0.42f).toInt()
                        if (keyCode == KeyEvent.KEYCODE_VOLUME_DOWN) { sv.smoothScrollBy(0, step); return@setOnKeyListener true }
                        if (keyCode == KeyEvent.KEYCODE_VOLUME_UP) { sv.smoothScrollBy(0, -step); return@setOnKeyListener true }
                    }
                    false
                }
                dlg.show()
            }
        }.start()
    }

    /** Vault-level tools menu covering Diagnostics, Daily Backups, Personas Batch/Compare, Lorebook, and .docx Template (#131-140, #189-200). */
    fun openVaultToolsMenu(
        personas: JSONArray,
        activePersona: JSONObject?,
        hasPin: Boolean,
        onPersonasUpdated: () -> Unit,
        onExportBlankTemplate: () -> Unit,
        onGlobalSearchOpenStory: (String) -> Unit,
        onStatus: (String) -> Unit
    ) {
        val opts = arrayOf(
            "Compare two girls side-by-side",
            "Batch move girls into a folder",
            "Restore daily auto-backup snapshot",
            "Export blank .docx Persona Template",
            "Shared Universe Lorebook",
            "Search across all saved stories",
            "Prompt & context budget inspector",
            "8GB speed benchmark (TTFT + tok/s)",
            "Vault & PC system health check",
            "View local private crash log"
        )
        AlertDialog.Builder(activity)
            .setTitle("Vault Tools & Diagnostics")
            .setItems(opts) { _, which ->
                when (which) {
                    0 -> openCompareGirlsDialog(personas, onStatus)
                    1 -> openBatchFolderDialog(personas, onPersonasUpdated, onStatus)
                    2 -> openDailyBackupsDialog(onPersonasUpdated, onStatus)
                    3 -> onExportBlankTemplate()
                    4 -> PrivateDiagnostics.openLoreManagerDialog(activity, api)
                    5 -> PrivateDiagnostics.openGlobalSearchDialog(activity, api, onGlobalSearchOpenStory)
                    6 -> PrivateDiagnostics.openPromptInspectorDialog(activity, api, activePersona, "")
                    7 -> PrivateDiagnostics.openBenchmarkDialog(activity, api, activePersona, activePersona?.optBoolean("unfiltered", false) == true)
                    8 -> PrivateDiagnostics.openHealthCheckDialog(activity, api, personas.length(), hasPin)
                    9 -> PrivateDiagnostics.openCrashLogDialog(activity)
                }
            }
            .setNegativeButton("Close", null).show()
    }

    private fun openCompareGirlsDialog(personas: JSONArray, onStatus: (String) -> Unit) {
        if (personas.length() < 2) { onStatus("Need at least 2 saved girls to compare."); return }
        val names = Array(personas.length()) { personas.getJSONObject(it).optString("name", "Girl ${it + 1}") }
        var firstIdx = -1
        AlertDialog.Builder(activity).setTitle("Compare: Pick 1st girl")
            .setItems(names) { _, a ->
                firstIdx = a
                AlertDialog.Builder(activity).setTitle("Compare: Pick 2nd girl")
                    .setItems(names) { _, b ->
                        val p1 = personas.getJSONObject(firstIdx)
                        val p2 = personas.getJSONObject(b)
                        val c1 = p1.optJSONObject("character") ?: JSONObject()
                        val c2 = p2.optJSONObject("character") ?: JSONObject()
                        val summary = buildString {
                            appendLine("${p1.optString("name")}  vs  ${p2.optString("name")}")
                            appendLine("Age: ${c1.optString("age", "?")} | ${c2.optString("age", "?")}")
                            appendLine("Country: ${c1.optString("country", "-")} | ${c2.optString("country", "-")}")
                            appendLine("Preset: ${p1.optString("preset", "-")} | ${p2.optString("preset", "-")}")
                            appendLine("Temp: ${p1.optDouble("temperature", 0.9)} | ${p2.optDouble("temperature", 0.9)}")
                            appendLine("Setting: ${c1.optString("setting", "-")} | ${c2.optString("setting", "-")}")
                            appendLine("Sensory: ${p1.optString("sensory_anchor", "-")} | ${p2.optString("sensory_anchor", "-")}")
                        }
                        AlertDialog.Builder(activity).setTitle("Side-by-Side Comparison").setMessage(summary).setPositiveButton("Close", null).show()
                    }.show()
            }.show()
    }

    private fun openBatchFolderDialog(personas: JSONArray, onUpdated: () -> Unit, onStatus: (String) -> Unit) {
        if (personas.length() == 0) { onStatus("No saved girls yet."); return }
        val names = Array(personas.length()) { personas.getJSONObject(it).optString("name", "Girl ${it + 1}") }
        val checked = BooleanArray(personas.length())
        val folderEt = EditText(activity).apply { hint = "Target folder name (e.g. Favorites)" }
        AlertDialog.Builder(activity).setTitle("Select girls to move")
            .setMultiChoiceItems(names, checked) { _, w, c -> checked[w] = c }
            .setPositiveButton("Next") { _, _ ->
                AlertDialog.Builder(activity).setTitle("Destination folder")
                    .setView(folderEt)
                    .setPositiveButton("Move") { _, _ ->
                        val fName = folderEt.text.toString().trim()
                        var count = 0
                        for (i in 0 until personas.length()) {
                            if (checked[i]) { personas.getJSONObject(i).put("folder", fName); count++ }
                        }
                        PrivateCryptoVault.putProtectedString(store, "personas", personas.toString())
                        onUpdated()
                        onStatus("Moved $count girl(s) into \"${fName.ifEmpty { "Uncategorized" }}\".")
                    }.setNegativeButton("Cancel", null).show()
            }.setNegativeButton("Cancel", null).show()
    }

    private fun openDailyBackupsDialog(onRestored: () -> Unit, onStatus: (String) -> Unit) {
        val files = PrivateCryptoVault.listDailyBackups(activity)
        if (files.isEmpty()) { onStatus("No daily backups yet (created automatically as you use Vault)."); return }
        val names = files.map { "${it.name} (${it.length() / 1024} KB)" }.toTypedArray()
        AlertDialog.Builder(activity).setTitle("Daily Auto-Backups")
            .setItems(names) { _, which ->
                val raw = try { files[which].readText() } catch (_: Exception) { "" }
                if (raw.startsWith("[")) {
                    PrivateCryptoVault.putProtectedString(store, "personas", raw)
                    onRestored()
                    onStatus("Restored roster from ${files[which].name}.")
                } else onStatus("Backup unreadable.")
            }.setNegativeButton("Cancel", null).show()
    }
}
