package com.gremlin.app.local

import android.app.AlertDialog
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.SeekBar
import android.widget.TextView
import org.json.JSONArray
import org.json.JSONObject

/**
 * Batch B+C Engine UI (#301-500):
 * - Connected Room Floorplan switcher (#301-320)
 * - Persistent Consequences, Promises & Time-of-Night Clock (#321-360)
 * - Detailed Layer-by-Layer Wardrobe Stripper (#269)
 * - Cross-Session Relationship Ledger (#361-380)
 * - Trio Choreography & Split-Focus (#401-430)
 * - Smart 8GB Context Compact trigger (#381-400)
 */
object PrivateWorldEngine {

    fun openWorldHub(
        activity: PrivateChatActivity,
        api: PrivateApiClient,
        meta: JSONObject,
        persona: JSONObject?,
        hasMultipleGirls: Boolean,
        onMetaApplied: (JSONObject) -> Unit,
        onStatus: (String) -> Unit
    ) {
        val opts = ArrayList<String>().apply {
            add("🚪 Walk Into Connected Room (Floorplan)")
            add("🕰 In-Scene Night Clock & Consequences / Promises")
            add("👚 Detailed Clothing Layer Control (Outer / Top / Bottom / Under)")
            add("💞 Relationship Ledger (Trust / Boldness / Inside Jokes)")
            if (hasMultipleGirls) add("👥 Trio Chemistry & Split-Focus Choreography")
            add("🗜 Compress Long History (4B-CPU Smart Compact)")
        }
        AlertDialog.Builder(activity).setTitle("Living World & Continuity")
            .setItems(opts.toTypedArray()) { _, w ->
                when (opts[w]) {
                    opts[0] -> openFloorplanDialog(activity, api, meta, onMetaApplied, onStatus)
                    opts[1] -> openClockAndConsequencesDialog(activity, api, meta, onMetaApplied, onStatus)
                    opts[2] -> openClothingLayersDialog(activity, api, meta, onMetaApplied, onStatus)
                    opts[3] -> openRelationshipDialog(activity, api, persona?.optString("name").orEmpty(), meta.optCleanString("relationship_sheet", ""), onStatus)
                    "👥 Trio Chemistry & Split-Focus Choreography" -> openTrioDialog(activity, api, meta, onMetaApplied, onStatus)
                    else -> {
                        onStatus("Compacting earlier turns cleanly…")
                        Thread {
                            val r = api.call("/private/compact", "POST", JSONObject(), readTimeoutMs = 30_000)
                            activity.runOnUiThread {
                                if (r?.optBoolean("ok") == true) { onMetaApplied(r); onStatus("History compacted cleanly.") }
                                else onStatus(r?.optCleanString("error")?.ifEmpty { "Need 4+ turns first." } ?: "Couldn't compact.")
                            }
                        }.start()
                    }
                }
            }.setNegativeButton("Close", null).show()
    }

    private fun openFloorplanDialog(
        activity: PrivateChatActivity,
        api: PrivateApiClient,
        meta: JSONObject,
        onApplied: (JSONObject) -> Unit,
        onStatus: (String) -> Unit
    ) {
        val presets = linkedMapOf(
            "Balcony (Risk 80%)" to JSONObject().put("risk", 80).put("props", JSONArray().put("glass rail").put("night breeze")),
            "Living Room / Lounge (Risk 35%)" to JSONObject().put("risk", 35).put("props", JSONArray().put("leather sofa").put("drinks")),
            "Kitchen Island (Risk 25%)" to JSONObject().put("risk", 25).put("props", JSONArray().put("wine bottle").put("counter")),
            "Private Bedroom (Risk 5%)" to JSONObject().put("risk", 5).put("props", JSONArray().put("lamp").put("silk sheets")),
            "Hallway / Doorway (Risk 70%)" to JSONObject().put("risk", 70).put("props", JSONArray().put("door latch"))
        )
        val keys = presets.keys.toList()
        AlertDialog.Builder(activity).setTitle("Walk Into Connected Room (now: ${meta.optString("room", "Current")})")
            .setItems(keys.toTypedArray()) { _, w ->
                val chosen = keys[w]
                val cleanName = chosen.substringBefore(" (").trim()
                val fp = JSONObject()
                presets.forEach { (k, v) -> fp.put(k.substringBefore(" (").trim(), v) }
                Thread {
                    val r = api.call("/private/floorplan", "POST", JSONObject().put("floorplan", fp).put("move_to", cleanName))
                    activity.runOnUiThread {
                        if (r?.optBoolean("ok") == true) { onApplied(r); onStatus("Moved into $cleanName.") }
                    }
                }.start()
            }.setNegativeButton("Cancel", null).show()
    }

    private fun openClockAndConsequencesDialog(
        activity: PrivateChatActivity,
        api: PrivateApiClient,
        meta: JSONObject,
        onApplied: (JSONObject) -> Unit,
        onStatus: (String) -> Unit
    ) {
        val d = activity.resources.displayMetrics.density
        val box = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            val p = (16 * d).toInt(); setPadding(p, p / 2, p, 0)
        }
        val curC = meta.optJSONArray("consequences")?.let { a -> (0 until a.length()).joinToString("\n") { a.optString(it) } }.orEmpty()
        val curP = meta.optJSONArray("promises")?.let { a -> (0 until a.length()).joinToString("\n") { a.optString(it) } }.orEmpty()
        val conEt = EditText(activity).apply { hint = "Persistent consequences (1 per line, e.g. Door locked, Wine spilled)"; minLines = 3; setText(curC) }
        val proEt = EditText(activity).apply { hint = "Promises / Bets to collect (1 per line)"; minLines = 2; setText(curP) }
        val startClockCb = CheckBox(activity).apply {
            text = "Run Night Clock (+8 min per turn, starts 11:30 PM)"
            isChecked = !meta.isNull("clock_min")
        }
        box.addView(TextView(activity).apply { text = "Consequences"; textSize = 12f }); box.addView(conEt)
        box.addView(TextView(activity).apply { text = "Active Bets / Promises"; textSize = 12f }); box.addView(proEt)
        box.addView(startClockCb)
        AlertDialog.Builder(activity).setTitle("Clock & Consequences").setView(ScrollView(activity).apply { addView(box) })
            .setPositiveButton("Apply") { _, _ ->
                val cons = conEt.text.toString().lines().map { it.trim() }.filter { it.isNotEmpty() }
                val pros = proEt.text.toString().lines().map { it.trim() }.filter { it.isNotEmpty() }
                val body = JSONObject()
                    .put("consequences", JSONArray(cons))
                    .put("promises", JSONArray(pros))
                    .put("clock_min", if (startClockCb.isChecked) (if (meta.isNull("clock_min")) 1410 else meta.optInt("clock_min")) else JSONObject.NULL)
                Thread {
                    val r = api.call("/private/consequences", "POST", body)
                    activity.runOnUiThread { if (r?.optBoolean("ok") == true) { onApplied(r); onStatus("Updated clock & consequences.") } }
                }.start()
            }.setNegativeButton("Cancel", null).show()
    }

    private fun openClothingLayersDialog(
        activity: PrivateChatActivity,
        api: PrivateApiClient,
        meta: JSONObject,
        onApplied: (JSONObject) -> Unit,
        onStatus: (String) -> Unit
    ) {
        val cur = meta.optJSONObject("clothing_layers") ?: JSONObject()
        val d = activity.resources.displayMetrics.density
        val box = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            val p = (16 * d).toInt(); setPadding(p, p / 2, p, 0)
        }
        val fields = listOf("outer" to "Outer layer", "top" to "Top", "bottom" to "Bottom", "under" to "Underwear", "footwear" to "Footwear")
        val ets = fields.map { (k, lbl) ->
            EditText(activity).apply { hint = "$lbl (write 'removed' or describe)"; setText(cur.optString(k)) }.also { box.addView(it) }
        }
        AlertDialog.Builder(activity).setTitle("Clothing Layer Continuity").setView(ScrollView(activity).apply { addView(box) })
            .setPositiveButton("Save Layers") { _, _ ->
                val obj = JSONObject()
                fields.forEachIndexed { i, (k, _) ->
                    val v = ets[i].text.toString().trim()
                    if (v.isNotEmpty()) obj.put(k, v)
                }
                Thread {
                    val r = api.call("/private/consequences", "POST", JSONObject().put("clothing_layers", obj))
                    activity.runOnUiThread { if (r?.optBoolean("ok") == true) { onApplied(r); onStatus("Updated clothing layers.") } }
                }.start()
            }.setNegativeButton("Cancel", null).show()
    }

    private fun openRelationshipDialog(
        activity: PrivateChatActivity,
        api: PrivateApiClient,
        personaName: String,
        liveRelationshipSheet: String,
        onStatus: (String) -> Unit
    ) {
        if (personaName.isEmpty()) { onStatus("Select a girl first."); return }
        Thread {
            val doc = api.call("/private/relationship?name=" + android.net.Uri.encode(personaName), "GET", null) ?: JSONObject()
            activity.runOnUiThread {
                val d = activity.resources.displayMetrics.density
                val box = LinearLayout(activity).apply {
                    orientation = LinearLayout.VERTICAL
                    val p = (16 * d).toInt(); setPadding(p, p / 2, p, 0)
                }
                if (liveRelationshipSheet.isNotEmpty()) {
                    box.addView(TextView(activity).apply {
                        text = "Live Scene Relationship Sheet:\n$liveRelationshipSheet"
                        textSize = 13f
                        setPadding(0, 0, 0, (10 * d).toInt())
                    })
                }
                val trustSeek = SeekBar(activity).apply { max = 100; progress = doc.optInt("trust", 40) }
                val boldSeek = SeekBar(activity).apply { max = 100; progress = doc.optInt("boldness", 45) }
                val jokes = doc.optJSONArray("inside_jokes")?.let { a -> (0 until a.length()).joinToString("\n") { a.optString(it) } }.orEmpty()
                val jokesEt = EditText(activity).apply { hint = "Shared inside jokes (1 per line)"; minLines = 3; setText(jokes) }
                box.addView(TextView(activity).apply { text = "Episodes completed: ${doc.optInt("episodes", 0)}" })
                box.addView(TextView(activity).apply { text = "Trust (${trustSeek.progress}%)" }); box.addView(trustSeek)
                box.addView(TextView(activity).apply { text = "Boldness (${boldSeek.progress}%)" }); box.addView(boldSeek)
                box.addView(jokesEt)
                AlertDialog.Builder(activity).setTitle("Relationship Ledger: $personaName")
                    .setView(ScrollView(activity).apply { addView(box) })
                    .setPositiveButton("Save") { _, _ ->
                        val jk = jokesEt.text.toString().lines().map { it.trim() }.filter { it.isNotEmpty() }
                        Thread {
                            val r = api.call("/private/relationship", "POST", JSONObject()
                                .put("name", personaName)
                                .put("trust", trustSeek.progress)
                                .put("boldness", boldSeek.progress)
                                .put("inside_jokes", JSONArray(jk)))
                            activity.runOnUiThread { if (r?.optBoolean("ok") == true) onStatus("Updated relationship ledger.") }
                        }.start()
                    }.setNegativeButton("Close", null).show()
            }
        }.start()
    }

    private fun openTrioDialog(
        activity: PrivateChatActivity,
        api: PrivateApiClient,
        meta: JSONObject,
        onApplied: (JSONObject) -> Unit,
        onStatus: (String) -> Unit
    ) {
        val d = activity.resources.displayMetrics.density
        val box = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            val p = (16 * d).toInt(); setPadding(p, p / 2, p, 0)
        }
        val chemEt = EditText(activity).apply { hint = "Trio chemistry (e.g. Playful Rivals, Secret Crush Duo)"; setText(meta.optString("trio_chemistry")) }
        val splitEt = EditText(activity).apply { hint = "Split focus cue (e.g. Chloe distracts Nora while Elena pulls Mickey)"; minLines = 2; setText(meta.optString("split_focus")) }
        box.addView(chemEt); box.addView(splitEt)
        AlertDialog.Builder(activity).setTitle("Trio Choreography").setView(box)
            .setPositiveButton("Apply") { _, _ ->
                Thread {
                    val r = api.call("/private/trio", "POST", JSONObject()
                        .put("trio_chemistry", chemEt.text.toString().trim())
                        .put("split_focus", splitEt.text.toString().trim()))
                    activity.runOnUiThread { if (r?.optBoolean("ok") == true) { onApplied(r); onStatus("Updated trio choreography.") } }
                }.start()
            }.setNegativeButton("Cancel", null).show()
    }
}
