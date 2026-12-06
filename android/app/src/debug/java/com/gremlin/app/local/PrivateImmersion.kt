package com.gremlin.app.local

import android.app.AlertDialog
import android.content.SharedPreferences
import android.text.InputType
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.SeekBar
import android.widget.TextView
import org.json.JSONArray
import org.json.JSONObject

/**
 * Pure Roleplay & Scene Immersion Engine (#1-30 immersion pack):
 * keeps cast on-scene, physical, stubborn/in-character, and plot-driven.
 */
object PrivateImmersion {

    data class GenreTemplate(
        val title: String,
        val room: String,
        val roleGoal: String,
        val props: List<String>,
        val risk: Int,
        val stubbornness: Int,
        val arc: List<String>
    )

    fun gestureWheelActions(): List<Pair<String, String>> = listOf(
        "Step closer" to "*steps right into your space, locking eyes without saying a word*",
        "Chin tilt" to "*catches your chin gently between thumb and finger, tilting your face up*",
        "Whisper close" to "*leans right beside your ear, voice dropping low*",
        "Door lock" to "*reaches back and turns the lock with a quiet click*",
        "Take the drink" to "*lifts the glass from your hand and sets it aside on the table*",
        "Hold waist" to "*slides a palm low around your waist, keeping you from pulling back*",
        "Stay silent" to "[Silence: holds steady, unreadable eye contact without speaking]"
    )

    fun twistDeckOptions(): List<String> = listOf(
        "The lights cut out completely, pitching the room into dark silhouette and sudden closeness.",
        "Someone knocks sharply outside the door — footsteps pause right in the hallway.",
        "A cold drink spills onto the fabric right between you two.",
        "Thunder cracks nearby and the rain suddenly rattles hard against the glass.",
        "Her phone buzzes face-up on the table with an urgent message she deliberately flips over.",
        "Custom twist…"
    )

    fun genreTemplates(): List<GenreTemplate> = listOf(
        GenreTemplate(
            "Stranded Storm Cabin",
            "Wood-stove mountain cabin with rain drumming outside",
            "Keep you warm beside her while teasing how long you waited to make a move",
            listOf("whiskey glasses", "heavy wool blanket", "lantern"),
            10, 45,
            listOf("Rain locks you in", "Banter by the stove", "One blanket", "Heat turns up", "Slow embers")
        ),
        GenreTemplate(
            "After-Hours Corner Office",
            "Dark 30th-floor executive office overlooking midnight rain",
            "Test how bold you dare get while the night crew is still on the floor below",
            listOf("brass office key", "scotch decanter", "glass blinds"),
            70, 75,
            listOf("Hallway footsteps pass", "Lock turns", "Desk dare", "City-glow tension", "Secret truce")
        ),
        GenreTemplate(
            "Backstage VIP Booth",
            "Velvet-curtained booth off a crowded bass-heavy lounge",
            "Dare you not to get caught behind the heavy curtain",
            listOf("ice bucket", "champagne flute", "velvet curtain"),
            80, 60,
            listOf("Locked eyes across room", "Whispered dare", "Behind velvet curtain", "Footsteps outside", "Breathless rush")
        ),
        GenreTemplate(
            "High-Stakes Strip Wager",
            "Quiet penthouse game table at 1 AM",
            "Out-bluff you and collect bolder forfeits with every lost hand",
            listOf("card deck", "silk tie", "whiskey rocks"),
            20, 70,
            listOf("First wager", "Bluff called", "Forfeit collected", "Double or nothing", "Winner takes all")
        )
    )

    /** Rules live strictly server-side (local_plugins/private_rules.yaml); APK never scrubs prose. */
    fun scrubAiSlop(raw: String, extraBannedCsv: String = ""): String = raw

    fun openGestureWheel(onSendAction: (String) -> Unit) {
        // Rendered via caller's AlertDialog using gestureWheelActions()
    }

    fun openSceneEngineDialog(
        activity: PrivateChatActivity,
        api: PrivateApiClient,
        store: SharedPreferences,
        curMeta: JSONObject,
        hasSecondGirl: Boolean,
        onMetaApplied: (JSONObject) -> Unit,
        onStreamTwist: (path: String, body: JSONObject) -> Unit,
        onStatus: (String) -> Unit,
        onScenarioLoaded: ((title: String, room: String, roleGoal: String) -> Unit)? = null
    ) {
        val items = ArrayList<String>().apply {
            add("⚡ Plot Twist Deck (Shake the scene right now)")
            add("🔒 Scene Contract (Room, Goal & Clothing Layers)")
            add("🎲 Live Room Props Inventory")
            add("🌡 Risk, Stubbornness, Rivalry & Tease-Hold Dials")
            add("🃏 Dare / Strip Wager Mini-Game")
            add("🎭 5-Turn Micro-Arc Planner")
            add("🎬 Load Scenario Genre Template")
            if (hasSecondGirl) add("📱 Off-Screen Text / Door Knock Ping")
            add("🌅 Generate Morning-After / Epilogue Hook")
        }
        AlertDialog.Builder(activity)
            .setTitle("Scene & Roleplay Engine")
            .setItems(items.toTypedArray()) { _, which ->
                when (items[which]) {
                    items[0] -> openTwistDeckDialog(activity, onStreamTwist)
                    items[1] -> openContractDialog(activity, api, curMeta, onMetaApplied, onStatus)
                    items[2] -> openPropsDialog(activity, api, curMeta, onMetaApplied, onStatus)
                    items[3] -> openIntensityDialsDialog(activity, api, curMeta, onMetaApplied, onStatus)
                    items[4] -> openGameDialog(activity, api, curMeta, onMetaApplied, onStatus)
                    items[5] -> openMicroArcDialog(activity, api, curMeta, onMetaApplied, onStatus)
                    items[6] -> openGenreTemplatePicker(activity, api, onMetaApplied, onStatus, onScenarioLoaded)
                    "📱 Off-Screen Text / Door Knock Ping" -> onStreamTwist("/private/offscreen_ping", JSONObject())
                    else -> generateEpilogue(activity, api, onStatus)
                }
            }
            .setNegativeButton("Close", null).show()
    }

    private fun openTwistDeckDialog(activity: PrivateChatActivity, onStreamTwist: (String, JSONObject) -> Unit) {
        val opts = twistDeckOptions()
        AlertDialog.Builder(activity).setTitle("Plot Twist Deck")
            .setItems(opts.toTypedArray()) { _, w ->
                if (w < opts.size - 1) {
                    onStreamTwist("/private/twist", JSONObject().put("twist", opts[w]))
                } else {
                    val et = EditText(activity).apply { hint = "Describe surprise twist…" }
                    AlertDialog.Builder(activity).setTitle("Custom Scene Twist").setView(et)
                        .setPositiveButton("Drop it in") { _, _ ->
                            val t = et.text.toString().trim()
                            if (t.isNotEmpty()) onStreamTwist("/private/twist", JSONObject().put("twist", t))
                        }.setNegativeButton("Cancel", null).show()
                }
            }.setNegativeButton("Cancel", null).show()
    }

    private fun openContractDialog(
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
        val roomEt = EditText(activity).apply { hint = "Locked room / location"; setText(meta.optString("room")) }
        val goalEt = EditText(activity).apply { hint = "Her hidden / active scene goal"; setText(meta.optString("role_goal")) }
        val w1Et = EditText(activity).apply { hint = "Girl 1 wearing (layers)"; setText(meta.optString("wardrobe_1")) }
        val w2Et = EditText(activity).apply { hint = "Girl 2 wearing (optional)"; setText(meta.optString("wardrobe_2")) }
        val wYouEt = EditText(activity).apply { hint = "What YOU are wearing"; setText(meta.optString("clothing_you")) }
        box.addView(roomEt); box.addView(goalEt); box.addView(w1Et); box.addView(w2Et); box.addView(wYouEt)
        AlertDialog.Builder(activity).setTitle("Scene Contract Lock")
            .setView(ScrollView(activity).apply { addView(box) })
            .setPositiveButton("Lock") { _, _ ->
                val body = JSONObject()
                    .put("room", roomEt.text.toString().trim())
                    .put("role_goal", goalEt.text.toString().trim())
                    .put("wardrobe_1", w1Et.text.toString().trim())
                    .put("wardrobe_2", w2Et.text.toString().trim())
                    .put("clothing_you", wYouEt.text.toString().trim())
                Thread {
                    val r = api.call("/private/scene_pack", "POST", body)
                    activity.runOnUiThread {
                        if (r?.optBoolean("ok") == true) { onApplied(r); onStatus("Scene contract locked.") }
                    }
                }.start()
            }.setNegativeButton("Cancel", null).show()
    }

    private fun openPropsDialog(
        activity: PrivateChatActivity,
        api: PrivateApiClient,
        meta: JSONObject,
        onApplied: (JSONObject) -> Unit,
        onStatus: (String) -> Unit
    ) {
        val arr = meta.optJSONArray("props")
        val cur = (0 until (arr?.length() ?: 0)).joinToString(", ") { arr?.optString(it).orEmpty() }
        val et = EditText(activity).apply {
            hint = "Comma-separated props (e.g. ice cube, silk tie, hotel keycard)"
            setText(cur)
        }
        AlertDialog.Builder(activity).setTitle("Room Props Inventory").setView(et)
            .setPositiveButton("Save Props") { _, _ ->
                val list = et.text.toString().split(",").map { it.trim() }.filter { it.isNotEmpty() }.take(6)
                Thread {
                    val r = api.call("/private/scene_pack", "POST", JSONObject().put("props", JSONArray(list)))
                    activity.runOnUiThread {
                        if (r?.optBoolean("ok") == true) { onApplied(r); onStatus("Updated ${list.size} room props.") }
                    }
                }.start()
            }.setNegativeButton("Cancel", null).show()
    }

    private fun openIntensityDialsDialog(
        activity: PrivateChatActivity,
        api: PrivateApiClient,
        meta: JSONObject,
        onApplied: (JSONObject) -> Unit,
        onStatus: (String) -> Unit
    ) {
        val d = activity.resources.displayMetrics.density
        val box = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            val p = (16 * d).toInt(); setPadding(p, p / 2, p, p / 2)
        }
        val riskSeek = SeekBar(activity).apply { max = 100; progress = meta.optInt("privacy_risk", 20) }
        val stubSeek = SeekBar(activity).apply { max = 100; progress = meta.optInt("stubbornness", 40) }
        val rivSeek = SeekBar(activity).apply { max = 100; progress = meta.optInt("rivalry_heat", 30) }
        val teaseCb = CheckBox(activity).apply { text = "Tease-and-Hold (pulls back right at high tension)"; isChecked = meta.optBoolean("tease_hold", false) }
        box.addView(TextView(activity).apply { text = "Privacy / Getting-Caught Risk (${riskSeek.progress}%)" }); box.addView(riskSeek)
        box.addView(TextView(activity).apply { text = "Stubbornness / Anti-Yes-Man (${stubSeek.progress}%)" }); box.addView(stubSeek)
        box.addView(TextView(activity).apply { text = "Multi-Girl Rivalry / Alliance Heat (${rivSeek.progress}%)" }); box.addView(rivSeek)
        box.addView(teaseCb)
        AlertDialog.Builder(activity).setTitle("Roleplay Pressure Dials").setView(box)
            .setPositiveButton("Apply") { _, _ ->
                val body = JSONObject()
                    .put("privacy_risk", riskSeek.progress)
                    .put("stubbornness", stubSeek.progress)
                    .put("rivalry_heat", rivSeek.progress)
                    .put("tease_hold", teaseCb.isChecked)
                Thread {
                    val r = api.call("/private/scene_pack", "POST", body)
                    activity.runOnUiThread {
                        if (r?.optBoolean("ok") == true) { onApplied(r); onStatus("Updated roleplay pressure dials.") }
                    }
                }.start()
            }.setNegativeButton("Cancel", null).show()
    }

    private fun openGameDialog(
        activity: PrivateChatActivity,
        api: PrivateApiClient,
        meta: JSONObject,
        onApplied: (JSONObject) -> Unit,
        onStatus: (String) -> Unit
    ) {
        val g = meta.optJSONObject("dare_game") ?: JSONObject()
        val hasActive = g.optString("name").isNotEmpty()
        if (hasActive) {
            val scoreStr = "${g.optString("name")} — Her ${g.optInt("score_her")} vs You ${g.optInt("score_you")}\nStakes: ${g.optString("stakes")}"
            AlertDialog.Builder(activity).setTitle("Active Game").setMessage(scoreStr)
                .setPositiveButton("+1 Point for Her") { _, _ ->
                    Thread {
                        val r = api.call("/private/game", "POST", JSONObject().put("action", "score").put("point", "her"))
                        activity.runOnUiThread { if (r?.optBoolean("ok") == true) { onApplied(r); onStatus("She scored!") } }
                    }.start()
                }
                .setNeutralButton("+1 Point for You") { _, _ ->
                    Thread {
                        val r = api.call("/private/game", "POST", JSONObject().put("action", "score").put("point", "you"))
                        activity.runOnUiThread { if (r?.optBoolean("ok") == true) { onApplied(r); onStatus("You scored!") } }
                    }.start()
                }
                .setNegativeButton("End Game") { _, _ ->
                    Thread {
                        val r = api.call("/private/game", "POST", JSONObject().put("action", "clear"))
                        activity.runOnUiThread { if (r?.optBoolean("ok") == true) { onApplied(r); onStatus("Game cleared.") } }
                    }.start()
                }.show()
        } else {
            val nmEt = EditText(activity).apply { hint = "Game (e.g. Strip Poker, Truth or Dare, 20 Questions)" }
            val stEt = EditText(activity).apply { hint = "Stakes (e.g. loser drops one clothing item)" }
            val box = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL; setPadding(40, 12, 40, 0); addView(nmEt); addView(stEt) }
            AlertDialog.Builder(activity).setTitle("Start In-Scene Game").setView(box)
                .setPositiveButton("Start") { _, _ ->
                    Thread {
                        val r = api.call("/private/game", "POST", JSONObject().put("name", nmEt.text.toString().trim()).put("stakes", stEt.text.toString().trim()))
                        activity.runOnUiThread { if (r?.optBoolean("ok") == true) { onApplied(r); onStatus("In-scene game started.") } }
                    }.start()
                }.setNegativeButton("Cancel", null).show()
        }
    }

    private fun openMicroArcDialog(
        activity: PrivateChatActivity,
        api: PrivateApiClient,
        meta: JSONObject,
        onApplied: (JSONObject) -> Unit,
        onStatus: (String) -> Unit
    ) {
        val defaultSteps = listOf("Build tension", "Playful test & stall", "Cornered closer", "Payoff moment", "Quiet afterglow")
        val curSteps = meta.optJSONObject("micro_arc")?.optJSONArray("steps")?.let { a ->
            (0 until a.length()).map { a.optString(it) }
        }?.takeIf { it.isNotEmpty() } ?: defaultSteps
        val et = EditText(activity).apply {
            minLines = 5
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_MULTI_LINE
            setText(curSteps.joinToString("\n"))
        }
        AlertDialog.Builder(activity).setTitle("5-Turn Micro-Arc").setView(et)
            .setPositiveButton("Set Arc") { _, _ ->
                val list = et.text.toString().lines().map { it.trim() }.filter { it.isNotEmpty() }
                Thread {
                    val r = api.call("/private/arc", "POST", JSONObject().put("steps", JSONArray(list)))
                    activity.runOnUiThread { if (r?.optBoolean("ok") == true) { onApplied(r); onStatus("Micro-arc armed (${list.size} beats).") } }
                }.start()
            }
            .setNeutralButton("Clear") { _, _ ->
                Thread {
                    val r = api.call("/private/arc", "POST", JSONObject().put("steps", JSONArray()))
                    activity.runOnUiThread { if (r?.optBoolean("ok") == true) { onApplied(r); onStatus("Micro-arc cleared.") } }
                }.start()
            }
            .setNegativeButton("Cancel", null).show()
    }

    private fun openGenreTemplatePicker(
        activity: PrivateChatActivity,
        api: PrivateApiClient,
        onApplied: (JSONObject) -> Unit,
        onStatus: (String) -> Unit,
        onScenarioLoaded: ((title: String, room: String, roleGoal: String) -> Unit)? = null
    ) {
        val list = genreTemplates()
        val titles = list.map { "${it.title} (${it.risk}% risk)" }.toTypedArray()
        AlertDialog.Builder(activity).setTitle("Load Scenario Genre Setup")
            .setItems(titles) { _, w ->
                val t = list[w]
                onStatus("Loading \"${t.title}\"…")
                Thread {
                    val r1 = api.call("/private/scene_pack", "POST", JSONObject()
                        .put("room", t.room)
                        .put("role_goal", t.roleGoal)
                        .put("props", JSONArray(t.props))
                        .put("privacy_risk", t.risk)
                        .put("stubbornness", t.stubbornness))
                    api.call("/private/arc", "POST", JSONObject().put("steps", JSONArray(t.arc)))
                    activity.runOnUiThread {
                        if (r1?.optBoolean("ok") == true) {
                            onApplied(r1)
                            onStatus("Loaded \"${t.title}\" scene rules.")
                            onScenarioLoaded?.invoke(t.title, t.room, t.roleGoal)
                        } else {
                            val msg = "Couldn't load \"${t.title}\" — check desktop connection."
                            android.widget.Toast.makeText(activity, msg, android.widget.Toast.LENGTH_SHORT).show()
                            onStatus(msg)
                        }
                    }
                }.start()
            }.setNegativeButton("Cancel", null).show()
    }

    private fun generateEpilogue(activity: PrivateChatActivity, api: PrivateApiClient, onStatus: (String) -> Unit) {
        onStatus("Writing aftermath epilogue…")
        Thread {
            val r = api.call("/private/epilogue", "POST", JSONObject(), readTimeoutMs = 90_000)
            activity.runOnUiThread {
                val ep = r?.optString("epilogue").orEmpty().trim()
                AlertDialog.Builder(activity)
                    .setTitle("Next Morning / Aftermath")
                    .setMessage(ep.ifEmpty { "Need at least 1 exchange in scene first." })
                    .setPositiveButton("Close", null).show()
                onStatus("Ready.")
            }
        }.start()
    }
}
