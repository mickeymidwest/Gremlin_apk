package com.gremlin.app.local

import android.app.AlertDialog
import android.graphics.Color
import android.graphics.Typeface
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.SeekBar
import android.widget.Spinner
import android.widget.TextView
import com.gremlin.app.R
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.File
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

/**
 * Full Persona Creator / Editor / Cloner / Randomizer (#48, #51-61, #67, #69, #78-79).
 */
class PrivatePersonaEditor(
    private val activity: PrivateChatActivity,
    private val presets: Map<String, String>,
    private val api: PrivateApiClient,
    private val picsOf: (JSONObject) -> List<String>,
    private val launchSinglePic: ((String) -> Unit) -> Unit,
    private val launchMultiPics: ((List<String>) -> Unit) -> Unit,
    private val launchMultiGifs: ((List<String>) -> Unit) -> Unit,
    private val launchMultiVideos: ((List<String>) -> Unit) -> Unit,
    private val launchMediaFiles: ((List<String>) -> Unit) -> Unit
) {

    private fun presetLabel(keys: List<String>, checked: BooleanArray): String {
        val sel = keys.filterIndexed { i, _ -> checked[i] }
        return if (sel.isEmpty()) "Tap to pick her personality" else sel.joinToString(" + ")
    }

    private fun presetJoin(keys: List<String>, checked: BooleanArray): String =
        keys.filterIndexed { i, _ -> checked[i] }.joinToString(", ").ifEmpty { "Flirty" }

    fun openEditor(
        index: Int,
        list: JSONArray,
        paranoidMode: Boolean,
        onSave: (persona: JSONObject, saveAt: Int) -> Unit,
        onClone: (cloned: JSONObject) -> Unit,
        onStatus: (String) -> Unit,
        onExportDocx: ((JSONObject) -> Unit)? = null
    ) {
        val rawCur = if (index in 0 until list.length()) list.getJSONObject(index) else JSONObject()
        val (cur, _) = PrivatePersonaParser.reconcilePersonaJson(rawCur)
        // Silent background warmup (#194)
        if (api.hasServerConfig() && cur.optString("name").isNotEmpty()) {
            Thread { api.call("/private/warmup", "POST", JSONObject().put("persona", cur).put("unfiltered", cur.optBoolean("unfiltered", false)), 10_000) }.start()
        }
        openEditorWithObject(cur, if (index < 0) -1 else index, list, paranoidMode, onSave, onClone, onStatus, onExportDocx)
    }

    private fun openEditorWithObject(
        cur: JSONObject,
        index: Int,
        list: JSONArray,
        paranoidMode: Boolean,
        onSave: (persona: JSONObject, saveAt: Int) -> Unit,
        onClone: (cloned: JSONObject) -> Unit,
        onStatus: (String) -> Unit,
        onExportDocx: ((JSONObject) -> Unit)?
    ) {
        val keys = presets.keys.toList()
        fun field(h: String, v: String, lines: Int = 1): EditText = EditText(activity).apply {
            hint = h; setText(v)
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_CAP_SENTENCES or
                (if (lines > 1) InputType.TYPE_TEXT_FLAG_MULTI_LINE else 0)
            if (lines > 1) minLines = lines
        }

        val name = EditText(activity).apply { hint = "Name"; setText(cur.optString("name")) }
        val relationEt = field("Relation to you (e.g. daughter, mother, stepsister, friend's mom)", cur.optString("relation"))
        val addressEt = field("What she calls you (e.g. Dad, Mickey, sir)", cur.optString("address"))
        val relatedToEt = field("Also related to (name: role, e.g. Jessica: 12-year-old sister)", cur.optString("related_to"))
        val kinshipRow = LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL
            addView(relationEt, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
            addView(addressEt, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        }
        val desc = field("How YOU (the user) describe yourself", cur.optString("description"), 3)
        val folderEt = field("Folder / tags (e.g. Favorites, Modern, Sci-Fi)", cur.optString("folder"))
        val presetChecked = BooleanArray(keys.size) {
            keys[it] in cur.optString("preset", "Flirty").split(",").map { s -> s.trim() }
        }
        val presetBtn = Button(activity).apply {
            isAllCaps = false
            text = presetLabel(keys, presetChecked)
            setBackgroundResource(R.drawable.bg_pill_p)
            setTextColor(activity.getColor(R.color.pv_text))
            setOnClickListener {
                AlertDialog.Builder(activity)
                    .setTitle("Personality — mix & match")
                    .setMultiChoiceItems(keys.toTypedArray(), presetChecked) { _, which, isC -> presetChecked[which] = isC }
                    .setPositiveButton("OK") { _, _ -> text = presetLabel(keys, presetChecked) }
                    .setNegativeButton("Cancel", null).show()
            }
        }
        fun tacticSpinner(currentTactic: String): Spinner = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item, PrivateTactics.labels(currentTactic))
            setSelection(PrivateTactics.indexOf(currentTactic).coerceIn(0, PrivateTactics.list.size))
        }
        val tacticSpin = tacticSpinner(cur.optString("tactic"))
        val traitWeightsEt = field("Trait weights (e.g. 70% Playful / 30% Intense)", cur.optString("trait_weights"))
        val ticsEt = field("Speech quirks / verbal tics (optional)", cur.optString("verbal_tics"))
        val howMetEt = field("Relationship history / how you met", cur.optString("how_you_met"), 2)
        val hardNoEt = field("Boundaries / Hard-no list (tropes or words to avoid)", cur.optString("hard_no"))
        val bannedClichesEt = field("Custom banned clichés (comma-separated)", cur.optString("banned_cliches"))
        val trigWarmEt = field("Trigger: what warms/softens her up", cur.optString("trigger_warm"))
        val trigTeaseEt = field("Trigger: what makes her tease/push back", cur.optString("trigger_tease"))
        val secretTraitEt = field("Hidden secret trait (unlocks after turn 6)", cur.optString("secret_trait"))
        val customRuleEt = field("Extra author rule (appended to prompt)", cur.optString("custom_rule"))
        val loreTextEt = field("Shared lore / setting facts", cur.optString("lore_text"), 2)
        val pickLoreBtn = Button(activity).apply {
            isAllCaps = false; text = "Pick Shared Lorebook Card"
            setBackgroundResource(R.drawable.bg_pill_p)
            setTextColor(activity.getColor(R.color.pv_accent))
            setOnClickListener {
                PrivateDiagnostics.openLoreManagerDialog(activity, api) { picked ->
                    val existing = loreTextEt.text.toString().trim()
                    loreTextEt.setText(if (existing.isEmpty()) picked else "$existing\n$picked")
                }
            }
        }
        val earnGateCb = CheckBox(activity).apply {
            text = "Flirt-to-Earn progression gate (simmers first 3 turns)"
            isChecked = cur.optBoolean("earn_gate", false)
        }
        val offerChoicesCb = CheckBox(activity).apply {
            text = "Two Paths choice suggestions at bottom of replies"
            isChecked = cur.optBoolean("offer_choices", false)
        }
        val cardColorEt = field("Roster card accent hex (e.g. #E67EB6, optional)", cur.optString("card_color"))

        val styleCardLabels = listOf("Style Card: None", "Style: Minimalist", "Style: Noir Shadows", "Style: Playful Banter", "Style: Slow Lush")
        val styleCardValues = listOf("", "minimalist", "noir", "banter", "lush")
        val styleCardSpin = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item, styleCardLabels)
            setSelection(styleCardValues.indexOf(cur.optString("style_card", "").lowercase()).coerceAtLeast(0))
        }
        val dialectLabels = listOf("Cultural dialect: Balanced", "Dialect: Subtle/minimal", "Dialect: Rich idioms")
        val dialectValues = listOf("normal", "minimal", "rich")
        val dialectSpin = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item, dialectLabels)
            setSelection(dialectValues.indexOf(cur.optString("dialect_strength", "normal").lowercase()).coerceAtLeast(0))
        }
        val ratioLabels = listOf("Ratio: Balanced", "Ratio: Dialogue-heavy", "Ratio: Action-heavy")
        val ratioValues = listOf("balanced", "dialogue", "action")
        val ratioSpin = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item, ratioLabels)
            setSelection(ratioValues.indexOf(cur.optString("dialogue_ratio", "balanced").lowercase()).coerceAtLeast(0))
        }
        val memWeightLabels = listOf("Memory weight: Balanced", "Memory: Light whisper", "Memory: Strong recall")
        val memWeightValues = listOf("balanced", "light", "strong")
        val memWeightSpin = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item, memWeightLabels)
            setSelection(memWeightValues.indexOf(cur.optString("memory_weight", "balanced").lowercase()).coerceAtLeast(0))
        }

        val narrationOpts = listOf(
            "First person — she talks to you",
            "Second person — told together",
            "Story mode — written out, you steer"
        )
        val narration = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item, narrationOpts)
            setSelection(cur.optInt("narration", 0).coerceIn(0, 2))
        }
        val cadenceLabels = listOf("Cadence: Default", "Cadence: Casual texting", "Cadence: Cinematic prose", "Cadence: Punchy & direct")
        val cadenceValues = listOf("", "casual", "cinematic", "punchy")
        val cadenceSpin = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item, cadenceLabels)
            setSelection(cadenceValues.indexOf(cur.optString("cadence", "").lowercase()).coerceAtLeast(0))
        }
        val unfiltered = CheckBox(activity).apply {
            text = "Unfiltered model (loads on switch -- the 26B takes ~2-3 min to swap in from the hard drive)"
            isChecked = cur.optBoolean("unfiltered", false)
        }
        val unfilteredModelValues = mutableListOf(
            "",
            "gemma4-26b-a4b-uncensored",
            "l3-8b-stheno-v3.2",
            "mn-violet-lotus-12b",
            "qwen3.5-9b-abliterated",
            "llama-3.1-8b-abliterated",
            "qwen3-30b-a3b"
        )
        val unfilteredModelLabels = mutableListOf(
            "Unfiltered model: Default (desktop's default -- Gemma 4 26B-A4B Uncensored)",
            "Unfiltered model: Gemma 4 26B-A4B Uncensored (QAT MoE · best prose · slow swap)",
            "Unfiltered model: L3-8B Stheno v3.2 (Fast 8B RP)",
            "Unfiltered model: MN-Violet-Lotus-12B (Rich 12B Prose)",
            "Unfiltered model: Qwen3.5-9B Abliterated (Smart 9B)",
            "Unfiltered model: Llama-3.1-8B Abliterated (Light 8B)",
            "Unfiltered model: Qwen3-30B-A3B Abliterated (MoE Deep)"
        )
        val secModelValues = mutableListOf(
            "",
            "__same__",
            "gemma4-26b-a4b-uncensored",
            "l3-8b-stheno-v3.2-cpu",
            "l3-8b-stheno-v3.2",
            "mn-violet-lotus-12b",
            "qwen3.5-9b-abliterated",
            "llama-3.1-8b-abliterated",
            "qwen3-30b-a3b"
        )
        fun slotModelLabels(tag: String) = mutableListOf(
            "$tag LLM: Auto distinct voice (CPU zero-swap)",
            "$tag LLM: Same as Girl 1 (no swap)",
            "$tag LLM: Gemma 4 26B-A4B Uncensored (GPU · swaps every turn unless Girl 1 uses it too)",
            "$tag LLM: L3-8B Stheno v3.2 (CPU · Zero Swap)",
            "$tag LLM: L3-8B Stheno v3.2 (Fast 8B GPU)",
            "$tag LLM: MN-Violet-Lotus-12B (Rich 12B GPU)",
            "$tag LLM: Qwen3.5-9B Abliterated (Smart 9B GPU)",
            "$tag LLM: Llama-3.1-8B Abliterated (Light 8B GPU)",
            "$tag LLM: Qwen3-30B-A3B Abliterated (MoE Deep)"
        )
        val secModelLabels = slotModelLabels("2nd girl")
        val thdModelValues = secModelValues.toMutableList()
        val thdModelLabels = slotModelLabels("3rd girl")
        val secModelAdapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item, secModelLabels)
        val thdModelAdapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item, thdModelLabels)
        val curSecModel = cur.optJSONObject("second")?.optCleanString("unfiltered_model", "")?.trim().orEmpty()
        val curThdModel = cur.optJSONObject("third")?.optCleanString("unfiltered_model", "")?.trim().orEmpty()
        val secondModelSpin = Spinner(activity).apply {
            adapter = secModelAdapter
            setSelection(secModelValues.indexOf(curSecModel).coerceAtLeast(0))
        }
        val thirdModelSpin = Spinner(activity).apply {
            adapter = thdModelAdapter
            setSelection(thdModelValues.indexOf(curThdModel).coerceAtLeast(0))
        }
        val curUnfilteredModel = cur.optCleanString("unfiltered_model", "").trim()
        val unfilteredModelAdapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item, unfilteredModelLabels)
        val unfilteredModelSpin = Spinner(activity).apply {
            adapter = unfilteredModelAdapter
            setSelection(unfilteredModelValues.indexOf(curUnfilteredModel).coerceAtLeast(0))
            var spinInit = false
            onItemSelectedListener = object : android.widget.AdapterView.OnItemSelectedListener {
                override fun onItemSelected(parent: android.widget.AdapterView<*>?, view: View?, position: Int, id: Long) {
                    if (!spinInit) { spinInit = true; return }
                    if (position > 0) unfiltered.isChecked = true
                }
                override fun onNothingSelected(parent: android.widget.AdapterView<*>?) {}
            }
        }
        Thread {
            val r = api.call("/private/models", "GET", null, readTimeoutMs = 5_000)
            val arr = r?.optJSONArray("models") ?: return@Thread
            val defId = r.optCleanString("default").trim()
            var defLabel = ""
            for (i in 0 until arr.length()) {
                val m = arr.optJSONObject(i) ?: continue
                if (m.optCleanString("id").trim() == defId) defLabel = m.optCleanString("label").trim()
            }
            activity.runOnUiThread {
                if (defLabel.isNotEmpty()) {
                    // "Default" = whatever the desktop's rules say, shown by name
                    unfilteredModelLabels[0] = "Unfiltered model: Default (${defLabel.substringBefore(" (")})"
                }
                val prevId = unfilteredModelValues.getOrElse(unfilteredModelSpin.selectedItemPosition) { curUnfilteredModel }
                val prevSecId = secModelValues.getOrElse(secondModelSpin.selectedItemPosition) { curSecModel }
                val prevThdId = thdModelValues.getOrElse(thirdModelSpin.selectedItemPosition) { curThdModel }
                for (i in 0 until arr.length()) {
                    val m = arr.optJSONObject(i) ?: continue
                    val id = m.optCleanString("id").trim()
                    val lbl = m.optCleanString("label").trim()
                    val ready = m.optBoolean("ready", false)
                    if (id.isEmpty()) continue
                    val idx = unfilteredModelValues.indexOf(id)
                    val fullLbl = "Unfiltered model: $lbl" + if (!ready) " [not loaded]" else ""
                    if (idx >= 0) unfilteredModelLabels[idx] = fullLbl
                    else if (ready) {
                        unfilteredModelValues.add(id)
                        unfilteredModelLabels.add(fullLbl)
                    }
                    val suffix = lbl + if (!ready) " [not loaded]" else ""
                    val sIdx = secModelValues.indexOf(id)
                    if (sIdx >= 0) secModelLabels[sIdx] = "2nd girl LLM: $suffix"
                    else if (ready) { secModelValues.add(id); secModelLabels.add("2nd girl LLM: $suffix") }
                    val tIdx = thdModelValues.indexOf(id)
                    if (tIdx >= 0) thdModelLabels[tIdx] = "3rd girl LLM: $suffix"
                    else if (ready) { thdModelValues.add(id); thdModelLabels.add("3rd girl LLM: $suffix") }
                }
                unfilteredModelAdapter.notifyDataSetChanged()
                secModelAdapter.notifyDataSetChanged()
                thdModelAdapter.notifyDataSetChanged()
                val nextPos = unfilteredModelValues.indexOf(prevId)
                if (nextPos >= 0 && nextPos != unfilteredModelSpin.selectedItemPosition) {
                    unfilteredModelSpin.setSelection(nextPos)
                }
                val nextSecPos = secModelValues.indexOf(prevSecId)
                if (nextSecPos >= 0 && nextSecPos != secondModelSpin.selectedItemPosition) {
                    secondModelSpin.setSelection(nextSecPos)
                }
                val nextThdPos = thdModelValues.indexOf(prevThdId)
                if (nextThdPos >= 0 && nextThdPos != thirdModelSpin.selectedItemPosition) {
                    thirdModelSpin.setSelection(nextThdPos)
                }
            }
        }.start()
        val rememberMe = CheckBox(activity).apply {
            text = "Remember callbacks across sessions (local memory)"
            isChecked = cur.optBoolean("remember_me", false)
            visibility = if (paranoidMode) View.GONE else View.VISIBLE
        }
        val clearMemBtn = Button(activity).apply {
            text = "Clear her saved memories"
            isAllCaps = false
            setBackgroundResource(R.drawable.bg_pill_p)
            setTextColor(activity.getColor(R.color.pv_text_dim))
            visibility = if (!paranoidMode && cur.optString("name").isNotEmpty()) View.VISIBLE else View.GONE
            setOnClickListener {
                val nm = name.text.toString().trim().ifEmpty { cur.optString("name") }
                if (nm.isEmpty()) return@setOnClickListener
                Thread {
                    val r = api.call("/private/memory/clear", "POST", JSONObject().put("name", nm))
                    activity.runOnUiThread {
                        onStatus(if (r?.optBoolean("ok") == true) "Cleared saved memories for $nm." else "Couldn't clear memories.")
                    }
                }.start()
            }
        }

        val ch = cur.optJSONObject("character") ?: JSONObject()
        val age = field("Age (floor 6+, clamped up automatically)", ch.optString("age"))
        val variantsArr = cur.optJSONArray("variants") ?: JSONArray()
        val country = field("Where she's from (country — adds cultural idioms)", ch.optString("country"))
        val height = field("Height", ch.optString("height"))
        val build = field("Body type (petite, curvy, athletic, thick...)", ch.optString("build"))
        val hair = field("Hair color", ch.optString("hair"))
        val skin = field("Skin color", ch.optString("skin"))
        val eyes = field("Eye color", ch.optString("eyes"))
        val kinks = field("What she's into (kinks, turn-ons)", ch.optString("kinks"))
        val extras = field("Personality & extras", ch.optString("extras"), 2)
        val voiceTexture = field("Voice tone (e.g. low husky, warm bright, teasing)", ch.optString("voice_texture"))
        val scenario = field("Scenario / setup (place, outfits, vibe & what's happening)", cur.optString("scenario"), 4)
        val startersBtn = Button(activity).apply {
            isAllCaps = false; text = "⚡ Scene starters"
            setBackgroundResource(R.drawable.bg_pill_p)
            setTextColor(activity.getColor(R.color.pv_accent))
            setOnClickListener {
                val starters = listOf(
                    "Morning dare" to "It is 6:40am on a work morning and she is up before anyone else, in a sleep shirt, standing in the kitchen doorway while he tries to find his keys. On a dare, she pulls it up. No bra, no panties.",
                    "Movie night" to "Film on, lights low, the mother on one end of the couch. She drifts to the bed and gets on her hands and knees where he can see straight up her shorts, glancing over to check he is looking.",
                    "Caught in the bathroom" to "He is in the shower when the door opens. She needed the loo, she says -- and then does not leave, leaning on the sink with a towel round her.",
                    "Parents' bed" to "The big bed, their room, her scent in the pillow. She pulls him down onto it and tells him to be quick, because they will hear the car.",
                    "One blanket" to "Shared sofa, one blanket, everyone pretending to sleep. Her foot finds his leg under it, then her hand.",
                    "Show your sister" to "Big sister is told to show the little one how it is done. Little sister sits cross-legged at the foot of the bed, staring, asking questions.",
                    "Kitchen, bent over" to "She is doing the dishes in a short dress. He comes up behind her and she does not stop washing up -- just leans back and lets him lift the hem.",
                    "Parked car" to "Gravel car park after dark, engine off, her seat pushed back. Every light that sweeps past makes her stop."
                )
                AlertDialog.Builder(activity).setTitle("Scene starters")
                    .setItems(starters.map { it.first }.toTypedArray()) { _, w ->
                        scenario.setText(starters[w].second)
                        onStatus("Starter loaded -- tweak it.")
                    }.setNegativeButton("Cancel", null).show()
            }
        }
        val sceneHomeEt = field("Who is home & where (Mom: work until 6; Dad: lounge, door ajar)", cur.optString("scene_home"))
        val doorsEt = field("Doors (bedroom: open; lounge: ajar; front: locked)", cur.optString("scene_doors"))
        val ambienceEt = field("Room sound (TV low, shower running, stair creak)", cur.optString("ambience"))
        val interrupt = SeekBar(activity).apply { max = 10; progress = cur.optInt("interrupt_after", 0) }
        val thirdModeValues = listOf("join", "watch")
        val thirdModeSpin = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item,
                listOf("3rd girl: joins in", "3rd girl: watches only"))
            setSelection(thirdModeValues.indexOf(cur.optString("third_mode", "join")).coerceAtLeast(0))
        }
        val parentsOutBtn = Button(activity).apply {
            isAllCaps = false; text = "Nobody home"
            setBackgroundResource(R.drawable.bg_pill_p)
            setTextColor(activity.getColor(R.color.pv_accent))
            setOnClickListener {
                sceneHomeEt.setText("Nobody home -- Mum at work until 6, Dad out, front door locked")
                if (doorsEt.text.toString().trim().isEmpty()) doorsEt.setText("bedroom: wide open; lounge: ajar; front: locked")
                interrupt.progress = 4
                onStatus("Empty house set.")
            }
        }
        val whoKnowsEt = field("Who knows what (Dad suspects / Jessica thinks it is funny)", cur.optString("who_knows"))
        val risk = SeekBar(activity).apply { max = 100; progress = cur.optInt("risk", 50) }
        val registerValues = listOf("", "kid", "teen", "mom")
        val registerSpin = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item,
                listOf("Register: default", "Register: child", "Register: teenager", "Register: mother"))
            setSelection(registerValues.indexOf(cur.optString("register", "").lowercase()).coerceAtLeast(0))
        }
        val quickAgeRow = LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL
            for (n in listOf(6, 8, 10, 12, 14, 16, 18)) {
                addView(Button(activity).apply {
                    isAllCaps = false; text = "$n"
                    setBackgroundResource(R.drawable.bg_pill_p)
                    setOnClickListener {
                        age.setText("$n")
                        registerSpin.setSelection(if (n <= 10) 1 else if (n <= 15) 2 else 0)
                        onStatus("Age $n")
                    }
                })
            }
        }
        val eraBtn = Button(activity).apply {
            isAllCaps = false; text = "Save current look as an era (${variantsArr.length()})"
            setBackgroundResource(R.drawable.bg_pill_p)
            setTextColor(activity.getColor(R.color.pv_text_dim))
            setOnClickListener {
                val note = EditText(activity).apply {
                    hint = "e.g. seven, missing teeth, pink room"
                }
                val src = EditText(activity).apply { hint = "source link for this age (optional)" }
                val eraBox = LinearLayout(activity).apply {
                    orientation = LinearLayout.VERTICAL
                    addView(note); addView(src)
                }
                AlertDialog.Builder(activity).setTitle("Save era").setView(eraBox)
                    .setPositiveButton("Save") { _, _ ->
                        variantsArr.put(JSONObject()
                            .put("age", age.text.toString().trim())
                            .put("hair", hair.text.toString().trim())
                            .put("build", build.text.toString().trim())
                            .put("register", registerValues[registerSpin.selectedItemPosition.coerceIn(0, registerValues.lastIndex)])
                            .put("note", note.text.toString().trim())
                            .put("source", src.text.toString().trim()))
                        text = "Save current look as an era (${variantsArr.length()})"
                        onStatus("Era saved. Switch eras from Scene.")
                    }.setNegativeButton("Cancel", null).show()
            }
        }
        val hairStateValues = listOf("", "loose", "tied", "messy", "wet", "braided")
        val hairStateSpin = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item,
                listOf("Hair: as written", "Hair: loose", "Hair: tied up", "Hair: messy", "Hair: wet", "Hair: braided"))
            setSelection(hairStateValues.indexOf(cur.optString("hair_state", "").lowercase()).coerceAtLeast(0))
        }
        val makeupValues = listOf("", "fresh", "smeared", "gone")
        val makeupSpin = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item,
                listOf("Makeup: as written", "Makeup: fresh", "Makeup: smeared", "Makeup: gone"))
            setSelection(makeupValues.indexOf(cur.optString("makeup_state", "").lowercase()).coerceAtLeast(0))
        }
        val proseValues = listOf("", "terse", "lush")
        val proseSpin = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item,
                listOf("Prose: default", "Prose: terse / clipped", "Prose: lush / sensory"))
            setSelection(proseValues.indexOf(cur.optString("prose_style", "").lowercase()).coerceAtLeast(0))
        }
        val povValues = listOf("her", "him")
        val povSpin = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item,
                listOf("POV: her (she tells it)", "POV: him (Mickey tells it)"))
            setSelection(povValues.indexOf(cur.optString("pov", "her")).coerceAtLeast(0))
        }
        val undressEt = field("Undress order (shirt first, then shorts...)", cur.optString("undress_order"))
        val knowledgeEt = field("Established facts / canon (never contradict)", cur.optString("knowledge"), 2)
        val aliasesEt = field("Search aliases / screen names (comma separated)", cur.optString("aliases"))
        val sourcesEt = field("Source links for your own reference (one per line)", cur.optString("sources"), 2)
        val arcEt = field("Running story so far", cur.optString("arc"), 2)
        val recapEt = field("Last time… (recap)", cur.optString("recap"), 2)
        val bookmarkEt = field("Bookmarked moment (room, outfit, risk)", cur.optString("bookmark"))
        val dialogueOnlyCb = CheckBox(activity).apply {
            text = "Dialogue forward (mostly speech, barely any description)"
            isChecked = cur.optBoolean("dialogue_only", false)
        }
        val outfitValues = listOf("", "school", "sleep", "party", "swim", "shirt", "nothing")
        val outfitSpin = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item,
                listOf("Outfit: as described in the scene", "Outfit: school uniform", "Outfit: sleep clothes",
                    "Outfit: dressed up / party", "Outfit: swimsuit", "Outfit: his shirt only", "Outfit: nothing"))
            setSelection(outfitValues.indexOf(cur.optString("outfit_set", "").lowercase()).coerceAtLeast(0))
        }

        val intensity = SeekBar(activity).apply { max = 100; progress = cur.optInt("intensity", 50) }
        val pace = SeekBar(activity).apply { max = 100; progress = cur.optInt("pace", 35) }

        // Sampling dials (#78, #79)
        val curTemp = ((cur.optDouble("temperature", 0.90) - 0.50) * 100).toInt().coerceIn(0, 55)
        val curTopP = ((cur.optDouble("top_p", 0.92) - 0.60) * 100).toInt().coerceIn(0, 38)
        val curRep = ((cur.optDouble("repeat_penalty", 1.08) - 1.00) * 100).toInt().coerceIn(0, 25)
        val tempLabel = TextView(activity).apply { setTextColor(activity.getColor(R.color.pv_text_dim)); text = "Creativity (Temp): ${"%.2f".format(0.50 + curTemp / 100.0)}" }
        val tempSeek = SeekBar(activity).apply {
            max = 55; progress = curTemp
            setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
                override fun onProgressChanged(sb: SeekBar?, p: Int, f: Boolean) { tempLabel.text = "Creativity (Temp): ${"%.2f".format(0.50 + p / 100.0)}" }
                override fun onStartTrackingTouch(sb: SeekBar?) {}
                override fun onStopTrackingTouch(sb: SeekBar?) {}
            })
        }
        val topPLabel = TextView(activity).apply { setTextColor(activity.getColor(R.color.pv_text_dim)); text = "Nucleus focus (top_p): ${"%.2f".format(0.60 + curTopP / 100.0)}" }
        val topPSeek = SeekBar(activity).apply {
            max = 38; progress = curTopP
            setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
                override fun onProgressChanged(sb: SeekBar?, p: Int, f: Boolean) { topPLabel.text = "Nucleus focus (top_p): ${"%.2f".format(0.60 + p / 100.0)}" }
                override fun onStartTrackingTouch(sb: SeekBar?) {}
                override fun onStopTrackingTouch(sb: SeekBar?) {}
            })
        }
        val repLabel = TextView(activity).apply { setTextColor(activity.getColor(R.color.pv_text_dim)); text = "Repetition guard: ${"%.2f".format(1.00 + curRep / 100.0)}" }
        val repSeek = SeekBar(activity).apply {
            max = 25; progress = curRep
            setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
                override fun onProgressChanged(sb: SeekBar?, p: Int, f: Boolean) { repLabel.text = "Repetition guard: ${"%.2f".format(1.00 + p / 100.0)}" }
                override fun onStartTrackingTouch(sb: SeekBar?) {}
                override fun onStopTrackingTouch(sb: SeekBar?) {}
            })
        }

        // Second girl (#67, #69) + Third girl (#61)
        val twoGirls = CheckBox(activity).apply { text = "Two girls — she plays a second one too"; isChecked = cur.optJSONObject("second") != null }
        val secondWaits = CheckBox(activity).apply { text = "…2nd waits off-screen until summoned"; isChecked = cur.optBoolean("second_waits", false) }
        val waitTurnsSeek = SeekBar(activity).apply {
            max = 8
            progress = cur.optInt("wait_turns", if (cur.optBoolean("second_waits", false)) 3 else 0).coerceIn(0, 8)
        }
        fun waitLabelFor(turns: Int): String = if (turns <= 0) {
            "2nd girl delay: 0 — both start in opening scene"
        } else {
            "Off-screen hint arrives after $turns ${if (turns == 1) "turn" else "turns"}"
        }
        val waitTurnsLbl = TextView(activity).apply {
            setTextColor(activity.getColor(R.color.pv_text_dim))
            text = waitLabelFor(waitTurnsSeek.progress)
        }
        waitTurnsSeek.setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
            override fun onProgressChanged(sb: SeekBar?, p: Int, f: Boolean) {
                waitTurnsLbl.text = waitLabelFor(p)
                if (f && p == 0 && secondWaits.isChecked) secondWaits.isChecked = false
            }
            override fun onStartTrackingTouch(sb: SeekBar?) {}
            override fun onStopTrackingTouch(sb: SeekBar?) {}
        })
        val turnOrderOpts = listOf("Turn order: Both reply naturally", "Turn order: Alternate turns")
        val turnOrderSpin = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item, turnOrderOpts)
            setSelection(if (cur.optString("turn_order", "both") == "alternate") 1 else 0)
        }
        val banterVolleyCb = CheckBox(activity).apply {
            text = "2-beat banter volley (Girl 1 fires back a comeback to Girl 2)"
            isChecked = cur.optBoolean("banter_volley", false)
        }
        val sec = cur.optJSONObject("second") ?: JSONObject()
        val tactic2Spin = tacticSpinner(sec.optString("tactic"))
        val secCh = sec.optJSONObject("character") ?: JSONObject()
        val dynamicLabels = listOf("Dynamic: natural", "Dynamic: rivals", "Dynamic: conspiring", "Dynamic: protective", "Dynamic: teasing")
        val dynamicValues = listOf("", "rivals", "conspiring", "protective", "teasing")
        val twoDynamic = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item, dynamicLabels)
            setSelection(dynamicValues.indexOf(sec.optString("dynamic", "").lowercase()).coerceAtLeast(0))
        }
        val name2 = field("Second girl's name", sec.optString("name"))
        val rel2Et = field("Her relation to you (e.g. her little sister, her mother)", sec.optString("relation"))
        val addr2Et = field("What she calls you", sec.optString("address"))
        val preset2Checked = BooleanArray(keys.size) { keys[it] in sec.optString("preset", "Flirty").split(",").map { s -> s.trim() } }
        val preset2 = Button(activity).apply {
            isAllCaps = false; text = presetLabel(keys, preset2Checked)
            setBackgroundResource(R.drawable.bg_pill_p); setTextColor(activity.getColor(R.color.pv_text))
            setOnClickListener {
                AlertDialog.Builder(activity).setTitle("Her personality — mix & match")
                    .setMultiChoiceItems(keys.toTypedArray(), preset2Checked) { _, w, c -> preset2Checked[w] = c }
                    .setPositiveButton("OK") { _, _ -> text = presetLabel(keys, preset2Checked) }
                    .setNegativeButton("Cancel", null).show()
            }
        }
        val age2 = field("Her age (floor 6+)", secCh.optString("age"))
        val country2 = field("Her country", secCh.optString("country"))
        val build2 = field("Her build", secCh.optString("build"))
        val hair2 = field("Her hair", secCh.optString("hair"))
        val secDesc = field("Her personality / extras", sec.optString("description"), 2)
        val era2Et = field("Her era (e.g. five, tiny, hair in bunches)", sec.optString("era_note"))

        val thirdObj = cur.optJSONObject("third") ?: JSONObject()
        val tactic3Spin = tacticSpinner(thirdObj.optString("tactic"))
        val thirdCh = thirdObj.optJSONObject("character") ?: JSONObject()
        val g3MoreBox = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            visibility = View.GONE
        }
        val g3MoreBtn = Button(activity).apply {
            isAllCaps = false; text = "More 3rd-girl looks ▾"
            setBackgroundResource(R.drawable.bg_pill_p)
            setTextColor(activity.getColor(R.color.pv_text_dim))
            setOnClickListener {
                val show = g3MoreBox.visibility != View.VISIBLE
                g3MoreBox.visibility = if (show) View.VISIBLE else View.GONE
                text = if (show) "Fewer 3rd-girl looks ▴" else "More 3rd-girl looks ▾"
            }
        }
        val threeGirls = CheckBox(activity).apply { text = "Three girls — add a 3rd ensemble character"; isChecked = cur.optJSONObject("third") != null }
        val groupDynamicsEt = field("Group dynamics (how the 3 react to each other)", cur.optString("group_dynamics"), 2)
        val name3 = field("Third girl's name", thirdObj.optString("name"))
        val rel3Et = field("Her relation to you", thirdObj.optString("relation"))
        val era3Et = field("Her era (age / look note)", thirdObj.optString("era_note"))
        val addr3Et = field("What she calls you", thirdObj.optString("address"))
        val preset3Checked = BooleanArray(keys.size) { keys[it] in thirdObj.optString("preset", "Flirty").split(",").map { s -> s.trim() } }
        val preset3 = Button(activity).apply {
            isAllCaps = false; text = presetLabel(keys, preset3Checked)
            setBackgroundResource(R.drawable.bg_pill_p); setTextColor(activity.getColor(R.color.pv_text))
            setOnClickListener {
                AlertDialog.Builder(activity).setTitle("3rd Girl Personality — mix & match")
                    .setMultiChoiceItems(keys.toTypedArray(), preset3Checked) { _, w, c -> preset3Checked[w] = c }
                    .setPositiveButton("OK") { _, _ -> text = presetLabel(keys, preset3Checked) }
                    .setNegativeButton("Cancel", null).show()
            }
        }
        val threeDynamic = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item, dynamicLabels)
            setSelection(dynamicValues.indexOf(thirdObj.optString("dynamic", "").lowercase()).coerceAtLeast(0))
        }
        val age3 = field("3rd girl's age (floor 6+)", thirdCh.optString("age"))
        val country3 = field("3rd girl's country", thirdCh.optString("country"))
        val height3 = field("3rd girl's height", thirdCh.optString("height"))
        val build3 = field("3rd girl's build", thirdCh.optString("build"))
        val hair3 = field("3rd girl's hair", thirdCh.optString("hair"))
        val skin3 = field("3rd girl's skin", thirdCh.optString("skin"))
        val eyes3 = field("3rd girl's eyes", thirdCh.optString("eyes"))
        val kinks3 = field("3rd girl's kinks/turn-ons", thirdCh.optString("kinks"))
        val extras3 = field("3rd girl's extras", thirdCh.optString("extras"))
        val desc3 = field("3rd girl's personality / role", thirdObj.optString("description"), 2)
        g3MoreBox.addView(height3); g3MoreBox.addView(skin3); g3MoreBox.addView(eyes3)
        g3MoreBox.addView(kinks3); g3MoreBox.addView(extras3); g3MoreBox.addView(desc3)

        fun fillCast(primaryRel: String, secondName: String, secondRel: String, thirdName: String, thirdRel: String) {
            if (relationEt.text.toString().trim().isEmpty()) relationEt.setText(primaryRel)
            if (name2.text.toString().trim().isEmpty()) name2.setText(secondName)
            if (rel2Et.text.toString().trim().isEmpty()) rel2Et.setText(secondRel)
            if (relatedToEt.text.toString().trim().isEmpty()) relatedToEt.setText("$secondName ($secondRel)")
            twoGirls.isChecked = true
            if (thirdName.isNotEmpty()) {
                threeGirls.isChecked = true
                if (name3.text.toString().trim().isEmpty()) name3.setText(thirdName)
                if (rel3Et.text.toString().trim().isEmpty()) rel3Et.setText(thirdRel)
            }
        }
        val castPresetRow = LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL
            addView(Button(activity).apply {
                isAllCaps = false; text = "Sisters"
                setOnClickListener { fillCast("stepdaughter", "Jessica", "her little sister", "", "") }
            })
            addView(Button(activity).apply {
                isAllCaps = false; text = "Mom+Daughter"
                setOnClickListener { fillCast("daughter", "Mom", "her mother", "", "") }
            })
            addView(Button(activity).apply {
                isAllCaps = false; text = "Mom+Dad+Daughter"
                setOnClickListener { fillCast("daughter", "Mom", "her mother", "Dad", "her father") }
            })
        }


        fun addMediaOrUrl(targetPaths: ArrayList<String>, targetIdx: IntArray, refreshFn: () -> Unit, girlLabel: String) {
            val counts = PrivateMediaHelper.countByKind(targetPaths)
            if (counts.photos >= PrivateMediaHelper.MAX_PHOTOS_PER_GIRL &&
                counts.gifs >= PrivateMediaHelper.MAX_GIFS_PER_GIRL &&
                counts.videos >= PrivateMediaHelper.MAX_VIDEOS_PER_GIRL
            ) {
                onStatus("$girlLabel already has 12 pics, 6 GIFs, and 3 vids — delete one first.")
                return
            }
            fun appendPicked(listAdded: List<String>) {
                val res = PrivateMediaHelper.filterAppendWithQuotas(targetPaths, listAdded)
                val addedSet = res.added.toHashSet()
                for (p in res.added) targetPaths.add(p)
                for (p in listAdded) {
                    if (p !in addedSet && p !in targetPaths) {
                        try { File(p).delete() } catch (_: Exception) {}
                    }
                }
                if (targetPaths.isNotEmpty()) targetIdx[0] = targetPaths.size - 1
                refreshFn()
                val skipMsg = PrivateMediaHelper.quotaSkipMessage(res)
                if (res.added.isNotEmpty() && skipMsg.isNotEmpty()) {
                    onStatus("Added ${res.added.size} to $girlLabel. $skipMsg")
                } else if (res.added.isNotEmpty()) {
                    onStatus("Added ${res.added.size} media item(s) to $girlLabel.")
                } else if (skipMsg.isNotEmpty()) {
                    onStatus("$girlLabel limit reached: $skipMsg")
                }
            }
            val opts = arrayOf(
                "\ud83d\uddbc Pick photos (${counts.photos}/${PrivateMediaHelper.MAX_PHOTOS_PER_GIRL})",
                "\ud83c\udf9e Pick GIFs (${counts.gifs}/${PrivateMediaHelper.MAX_GIFS_PER_GIRL})",
                "\ud83c\udfac Pick short videos (${counts.videos}/${PrivateMediaHelper.MAX_VIDEOS_PER_GIRL})",
                "\ud83d\udcc1 Pick GIF / video / photo file(s)",
                "\ud83c\udf10 Download from URL(s)"
            )
            AlertDialog.Builder(activity).setTitle("Add media ($girlLabel)")
                .setItems(opts) { _, which ->
                    when (which) {
                        0 -> {
                            if (counts.photos >= PrivateMediaHelper.MAX_PHOTOS_PER_GIRL && counts.gifs >= PrivateMediaHelper.MAX_GIFS_PER_GIRL) {
                                onStatus("Max ${PrivateMediaHelper.MAX_PHOTOS_PER_GIRL} photos & ${PrivateMediaHelper.MAX_GIFS_PER_GIRL} GIFs for $girlLabel — delete one first.")
                            } else launchMultiPics(::appendPicked)
                        }
                        1 -> {
                            if (counts.gifs >= PrivateMediaHelper.MAX_GIFS_PER_GIRL) {
                                onStatus("Max ${PrivateMediaHelper.MAX_GIFS_PER_GIRL} GIFs per girl — delete one first.")
                            } else launchMultiGifs(::appendPicked)
                        }
                        2 -> {
                            if (counts.videos >= PrivateMediaHelper.MAX_VIDEOS_PER_GIRL) {
                                onStatus("Max ${PrivateMediaHelper.MAX_VIDEOS_PER_GIRL} videos per girl — delete one first.")
                            } else launchMultiVideos(::appendPicked)
                        }
                        3 -> launchMediaFiles(::appendPicked)
                        else -> PrivateUrlImporter.openImportDialog(
                            activity, api,
                            modeTitle = "Download $girlLabel photos, GIFs or clips",
                            picsOnly = true,
                            onStatus = onStatus
                        ) { _, paths -> appendPicked(paths) }
                    }
                }.setNegativeButton("Cancel", null).show()
        }

        class MediaVaultRow(
            val paths: ArrayList<String>,
            val curIdx: IntArray,
            val refresh: () -> Unit,
            val row: LinearLayout
        )

        val d = activity.resources.displayMetrics.density
        val previewSz = (64 * d).toInt()
        fun buildMediaVaultRow(
            initialSource: JSONObject,
            girlLabel: String,
            addPrefix: String
        ): MediaVaultRow {
            val paths = ArrayList<String>().also { picsOf(initialSource).forEach(it::add) }
            val curIdx = intArrayOf(0)
            val previewImg = ImageView(activity).apply {
                scaleType = ImageView.ScaleType.CENTER_CROP
                layoutParams = FrameLayout.LayoutParams(previewSz, previewSz)
            }
            val badgeTv = TextView(activity).apply {
                textSize = 9f
                typeface = Typeface.DEFAULT_BOLD
                setTextColor(Color.WHITE)
                setBackgroundColor(0xBB000000.toInt())
                val hp = (4 * d).toInt()
                val vp = (1 * d).toInt()
                setPadding(hp, vp, hp, vp)
                visibility = View.GONE
            }
            val previewBox = FrameLayout(activity).apply {
                layoutParams = LinearLayout.LayoutParams(previewSz, previewSz).apply {
                    rightMargin = (6 * d).toInt()
                }
                setBackgroundColor(0x22FFFFFF)
                addView(previewImg)
                addView(badgeTv, FrameLayout.LayoutParams(
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    ViewGroup.LayoutParams.WRAP_CONTENT,
                    Gravity.BOTTOM or Gravity.END
                ))
            }
            val addBtn = Button(activity).apply { isAllCaps = false }
            val countsTv = TextView(activity).apply {
                textSize = 11f
                setTextColor(activity.getColor(R.color.pv_text_dim))
                setPadding(0, (3 * d).toInt(), 0, (4 * d).toInt())
            }
            val refresh = {
                if (paths.isEmpty()) {
                    PrivateMediaHelper.stopImageAnimation(previewImg)
                    previewImg.setImageDrawable(null)
                    badgeTv.visibility = View.GONE
                } else {
                    if (curIdx[0] !in paths.indices) curIdx[0] = 0
                    val curPath = paths[curIdx[0]]
                    PrivateMediaHelper.bindImageOrGif(previewImg, curPath, animate = true)
                    val badge = PrivateMediaHelper.mediaBadge(curPath)
                    if (badge.isNotEmpty()) {
                        badgeTv.text = badge
                        badgeTv.visibility = View.VISIBLE
                    } else {
                        badgeTv.visibility = View.GONE
                    }
                }
                addBtn.text = "$addPrefix (${paths.size}/${PrivateMediaHelper.MAX_MEDIA_PER_GIRL})"
                countsTv.text = PrivateMediaHelper.formatQuotaSummary(paths)
            }
            refresh()
            previewBox.setOnClickListener {
                if (paths.size > 1) {
                    curIdx[0] = (curIdx[0] + 1) % paths.size
                    refresh()
                }
            }
            addBtn.setOnClickListener { addMediaOrUrl(paths, curIdx, refresh, girlLabel) }
            val removeBtn = Button(activity).apply {
                isAllCaps = false; text = "Del"
                setOnClickListener {
                    if (paths.isNotEmpty()) {
                        paths.removeAt(curIdx[0].coerceIn(0, paths.size - 1))
                        refresh()
                    }
                }
            }
            fun makeMain(index: Int) {
                if (index !in 1 until paths.size) return
                val chosen = paths.removeAt(index)
                paths.add(0, chosen)
                curIdx[0] = 0
                refresh()
                onStatus("Main pic updated")
            }
            val mainBtn = Button(activity).apply {
                isAllCaps = false; text = "Main"
                setOnClickListener {
                    if (paths.size < 2) {
                        onStatus("Add more than one pic, then pick which is her main.")
                        return@setOnClickListener
                    }
                    val labels = paths.mapIndexed { i, path ->
                        val mark = if (i == 0) "✓ " else ""
                        "$mark${File(path).name.take(38)}${if (i == 0) "  (current main)" else ""}"
                    }.toTypedArray()
                    AlertDialog.Builder(activity)
                        .setTitle("Pick her main picture")
                        .setItems(labels) { _, which -> makeMain(which) }
                        .setNegativeButton("Cancel", null)
                        .show()
                }
            }
            previewBox.setOnLongClickListener {
                if (paths.isNotEmpty()) {
                    curIdx[0] = 0
                    refresh()
                    onStatus("Back to her main pic")
                }
                true
            }
            addBtn.layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
            val controlsRow = LinearLayout(activity).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                addView(previewBox)
                addView(addBtn)
                addView(mainBtn)
                addView(removeBtn)
            }
            countsTv.setOnLongClickListener {
                AlertDialog.Builder(activity).setTitle("Album")
                    .setItems(arrayOf("Sort: newest first", "Sort: oldest first",
                        "Sort: photos, then videos", "Sort: videos, then photos", "Export this album (.zip)")) { _, w ->
                        when (w) {
                            0 -> paths.sortByDescending { File(it).lastModified() }
                            1 -> paths.sortBy { File(it).lastModified() }
                            2 -> paths.sortBy { if (PrivateMediaHelper.isVideoPath(it)) 1 else 0 }
                            3 -> paths.sortBy { if (PrivateMediaHelper.isVideoPath(it)) 0 else 1 }
                            else -> {
                                onStatus("Zipping ${paths.size} items…")
                                Thread {
                                    val buf = ByteArrayOutputStream()
                                    try {
                                        ZipOutputStream(buf).use { z ->
                                            paths.forEachIndexed { i, path ->
                                                val f = File(path)
                                                if (!f.isFile) return@forEachIndexed
                                                z.putNextEntry(ZipEntry("%02d_%s".format(i + 1, f.name)))
                                                f.inputStream().use { it.copyTo(z) }
                                                z.closeEntry()
                                            }
                                        }
                                        val bytes = buf.toByteArray()
                                        activity.runOnUiThread {
                                            activity.exportDownload("${girlLabel.replace(Regex("[^A-Za-z0-9_-]"), "_")}-album.zip", bytes)
                                        }
                                    } catch (_: Exception) {
                                        activity.runOnUiThread { onStatus("Export failed.") }
                                    }
                                }.start()
                            }
                        }
                        curIdx[0] = 0
                        refresh()
                    }
                    .setNegativeButton("Close", null)
                    .show()
                true
            }
            val container = LinearLayout(activity).apply {
                orientation = LinearLayout.VERTICAL
                addView(controlsRow)
                addView(countsTv)
            }
            return MediaVaultRow(paths, curIdx, refresh, container)
        }

        // Media vaults (#48 multi-select photos, GIFs, short videos + URL download)
        val vault2 = buildMediaVaultRow(sec, "2nd girl", "Add")
        val picPaths2 = vault2.paths; val refreshPic2 = vault2.refresh; val photoRow2 = vault2.row
        val vault1 = buildMediaVaultRow(cur, "Main girl", "Add")
        val picPaths = vault1.paths; val picIdx = vault1.curIdx; val refreshPic1 = vault1.refresh; val photoRow = vault1.row
        val roomBackdrop = arrayOf(cur.optString("backdrop_pic", ""))
        val backdropSet = ArrayList<String>().also { list ->
            cur.optJSONArray("backdrops")?.let { for (i in 0 until it.length()) list.add(it.optString(i)) }
        }
        val backdropSetBtn = Button(activity).apply {
            isAllCaps = false; text = "Add room backdrops (${backdropSet.size})"
            setBackgroundResource(R.drawable.bg_pill_p)
            setTextColor(activity.getColor(R.color.pv_text_dim))
            setOnClickListener {
                launchMultiPics { picked ->
                    backdropSet.addAll(picked.filter { it !in backdropSet })
                    text = "Add room backdrops (${backdropSet.size})"
                    onStatus("${backdropSet.size} backdrops saved — switch them in Scene.")
                }
            }
        }
        val roomBackdropBtn = Button(activity).apply {
            isAllCaps = false
            text = if (roomBackdrop[0].isNotEmpty()) "Room backdrop set (tap to change)" else "Pick separate room backdrop (photo / GIF)"
            setOnClickListener {
                launchSinglePic { p ->
                    roomBackdrop[0] = p
                    text = if (p.isNotEmpty()) "Room backdrop set (tap to change)" else "Pick separate room backdrop (photo / GIF)"
                }
            }
        }
        val vault3 = buildMediaVaultRow(thirdObj, "3rd girl", "Add")
        val picPaths3 = vault3.paths; val refreshPic3 = vault3.refresh; val photoRow3 = vault3.row

        fun pickRosterGirl(title: String, onPicked: (JSONObject) -> Unit) {
            if (list.length() == 0) { onStatus("No saved girls yet."); return }
            val namesArr = Array(list.length()) { idx -> list.getJSONObject(idx).optString("name", "Girl ${idx + 1}") }
            AlertDialog.Builder(activity).setTitle(title)
                .setItems(namesArr) { _, which -> onPicked(list.getJSONObject(which)) }
                .setNegativeButton("Cancel", null).show()
        }
        val linkGirl2Btn = Button(activity).apply {
            isAllCaps = false; text = "Link existing girl into 2nd slot"
            setOnClickListener {
                pickRosterGirl("Import girl as 2nd") { src ->
                    val c = src.optJSONObject("character") ?: JSONObject()
                    twoGirls.isChecked = true
                    name2.setText(src.optCleanString("name"))
                    val srcPresets = src.optCleanString("preset").split(",").map { s -> s.trim() }.toSet()
                    for (idx in keys.indices) preset2Checked[idx] = keys[idx] in srcPresets
                    preset2.text = presetLabel(keys, preset2Checked)
                    age2.setText(c.optCleanString("age"))
                    country2.setText(c.optCleanString("country"))
                    build2.setText(c.optCleanString("build"))
                    hair2.setText(c.optCleanString("hair"))
                    val extraBits = listOf(
                        c.optCleanString("kinks").takeIf { it.isNotEmpty() }?.let { "Into: $it" },
                        src.optCleanString("verbal_tics").takeIf { it.isNotEmpty() }?.let { "Speech: $it" },
                        src.optCleanString("extras").ifEmpty { c.optCleanString("extras") }.takeIf { it.isNotEmpty() }
                    ).filterNotNull().joinToString(" | ")
                    secDesc.setText(extraBits)
                    picPaths2.clear(); picPaths2.addAll(PrivateMediaHelper.filterAppendWithQuotas(emptyList(), picsOf(src)).added)
                    refreshPic2()
                    onStatus("Linked ${src.optCleanString("name")} into 2nd slot with her full persona.")
                }
            }
        }
        val linkGirl3Btn = Button(activity).apply {
            isAllCaps = false; text = "Link existing girl into 3rd slot"
            setOnClickListener {
                pickRosterGirl("Import girl as 3rd") { src ->
                    val c = src.optJSONObject("character") ?: JSONObject()
                    twoGirls.isChecked = true
                    threeGirls.isChecked = true
                    name3.setText(src.optCleanString("name"))
                    val srcPresets = src.optCleanString("preset").split(",").map { s -> s.trim() }.toSet()
                    for (idx in keys.indices) preset3Checked[idx] = keys[idx] in srcPresets
                    preset3.text = presetLabel(keys, preset3Checked)
                    age3.setText(c.optCleanString("age"))
                    country3.setText(c.optCleanString("country"))
                    height3.setText(c.optCleanString("height"))
                    build3.setText(c.optCleanString("build"))
                    hair3.setText(c.optCleanString("hair"))
                    skin3.setText(c.optCleanString("skin"))
                    eyes3.setText(c.optCleanString("eyes"))
                    kinks3.setText(c.optCleanString("kinks"))
                    extras3.setText(c.optCleanString("extras"))
                    desc3.setText(src.optCleanString("verbal_tics"))
                    picPaths3.clear(); picPaths3.addAll(PrivateMediaHelper.filterAppendWithQuotas(emptyList(), picsOf(src)).added)
                    refreshPic3()
                    onStatus("Linked ${src.optCleanString("name")} into 3rd slot with her full persona.")
                }
            }
        }

        // Top utility bar inside Editor: AI Draft Original (#51) + Health Check (#60)
        val healthBanner = TextView(activity).apply {
            textSize = 12f
            setTextColor(0xFFFFC24B.toInt())
            visibility = View.GONE
            setPadding(0, 6, 0, 8)
        }
        val draftBtn = Button(activity).apply {
            text = "✦ Draft original persona"
            isAllCaps = false
            setBackgroundResource(R.drawable.bg_pill_p)
            setTextColor(activity.getColor(R.color.pv_accent))
            setOnClickListener {
                val vibeEt = EditText(activity).apply { hint = "Vibe (e.g. noir jazz lounge, sunny terrace)" }
                AlertDialog.Builder(activity).setTitle("Draft original character locally")
                    .setView(vibeEt)
                    .setPositiveButton("Generate") { _, _ ->
                        onStatus("Drafting original character…")
                        Thread {
                            val r = api.call("/private/persona/draft", "POST", JSONObject().put("vibe", vibeEt.text.toString().trim()))
                            activity.runOnUiThread {
                                val dp = r?.optJSONObject("persona")
                                if (dp == null) { onStatus("Couldn't draft character."); return@runOnUiThread }
                                name.setText(dp.optString("name"))
                                age.setText(dp.optString("age"))
                                country.setText(dp.optString("country"))
                                hair.setText(dp.optString("hair"))
                                eyes.setText(dp.optString("eyes"))
                                ticsEt.setText(dp.optString("verbal_tics"))
                                val draftedScen = listOf(
                                    dp.optString("scenario").trim(),
                                    dp.optString("setting").trim(),
                                    dp.optString("clothes").trim()
                                ).filter { it.isNotEmpty() }.joinToString(" — ")
                                scenario.setText(draftedScen)
                                onStatus("Drafted original character ${dp.optString("name")} — tweak & Save.")
                            }
                        }.start()
                    }
                    .setNegativeButton("Cancel", null).show()
            }
        }
        val urlImportBtn = Button(activity).apply {
            text = "🌐 Import from URL(s)"
            isAllCaps = false
            setBackgroundResource(R.drawable.bg_pill_p)
            setTextColor(activity.getColor(R.color.pv_accent))
            setOnClickListener {
                PrivateUrlImporter.openImportDialog(
                    activity, api,
                    modeTitle = "Import bio & photos from URL(s)",
                    onStatus = onStatus
                ) { imp, paths ->
                    val chObj = imp.optJSONObject("character") ?: JSONObject()
                    if (imp.optString("name").isNotEmpty()) name.setText(imp.optString("name"))
                    val impPresets = imp.optString("preset").split(",").map { s -> s.trim() }.filter { it.isNotEmpty() }.toSet()
                    if (impPresets.isNotEmpty()) {
                        for (i in keys.indices) presetChecked[i] = keys[i] in impPresets
                        presetBtn.text = presetLabel(keys, presetChecked)
                    }
                    if (chObj.optString("age").isNotEmpty()) age.setText(chObj.optString("age"))
                    if (chObj.optString("country").isNotEmpty()) country.setText(chObj.optString("country"))
                    if (chObj.optString("build").isNotEmpty()) build.setText(chObj.optString("build"))
                    if (chObj.optString("hair").isNotEmpty()) hair.setText(chObj.optString("hair"))
                    if (chObj.optString("eyes").isNotEmpty()) eyes.setText(chObj.optString("eyes"))
                    if (chObj.optString("extras").isNotEmpty()) extras.setText(chObj.optString("extras"))
                    if (imp.optString("scenario").isNotEmpty()) scenario.setText(imp.optString("scenario"))
                    val res = PrivateMediaHelper.filterAppendWithQuotas(picPaths, paths)
                    picPaths.addAll(res.added)
                    if (paths.isNotEmpty()) { picIdx[0] = picPaths.size - 1; refreshPic1() }
                    onStatus("Loaded from URL" + if (paths.isNotEmpty()) " (+${paths.size} pics)" else "" + " — review & Save.")
                }
            }
        }

        fun assemblePersona(): JSONObject {
            val charObj = JSONObject()
                .put("age", age.text.toString().trim())
                .put("country", country.text.toString().trim())
                .put("height", height.text.toString().trim())
                .put("build", build.text.toString().trim())
                .put("hair", hair.text.toString().trim())
                .put("skin", skin.text.toString().trim())
                .put("eyes", eyes.text.toString().trim())
                .put("kinks", kinks.text.toString().trim())
                .put("extras", extras.text.toString().trim())
                .put("voice_texture", voiceTexture.text.toString().trim())
            val p = JSONObject()
                .put("name", name.text.toString().trim().ifEmpty { "Unnamed" })
                .put("relation", relationEt.text.toString().trim())
                .put("address", addressEt.text.toString().trim())
                .put("related_to", relatedToEt.text.toString().trim())
                .put("description", desc.text.toString().trim())
                .put("folder", folderEt.text.toString().trim())
                .put("preset", presetJoin(keys, presetChecked))
                .put("trait_weights", traitWeightsEt.text.toString().trim())
                .put("verbal_tics", ticsEt.text.toString().trim())
                .put("how_you_met", howMetEt.text.toString().trim())
                .put("hard_no", hardNoEt.text.toString().trim())
                .put("banned_cliches", bannedClichesEt.text.toString().trim())
                .put("trigger_warm", trigWarmEt.text.toString().trim())
                .put("trigger_tease", trigTeaseEt.text.toString().trim())
                .put("secret_trait", secretTraitEt.text.toString().trim())
                .put("custom_rule", customRuleEt.text.toString().trim())
                .put("lore_text", loreTextEt.text.toString().trim())
                .put("earn_gate", earnGateCb.isChecked)
                .put("offer_choices", offerChoicesCb.isChecked)
                .put("card_color", cardColorEt.text.toString().trim())
                .put("style_card", styleCardValues[styleCardSpin.selectedItemPosition.coerceIn(0, styleCardValues.lastIndex)])
                .put("dialect_strength", dialectValues[dialectSpin.selectedItemPosition.coerceIn(0, dialectValues.lastIndex)])
                .put("dialogue_ratio", ratioValues[ratioSpin.selectedItemPosition.coerceIn(0, ratioValues.lastIndex)])
                .put("memory_weight", memWeightValues[memWeightSpin.selectedItemPosition.coerceIn(0, memWeightValues.lastIndex)])
                .put("group_dynamics", groupDynamicsEt.text.toString().trim())
                .put("narration", narration.selectedItemPosition)
                .put("cadence", cadenceValues[cadenceSpin.selectedItemPosition.coerceIn(0, cadenceValues.lastIndex)])
                .put("unfiltered", unfiltered.isChecked)
                .put("unfiltered_model", unfilteredModelValues.getOrElse(unfilteredModelSpin.selectedItemPosition) { "" })
                .put("remember_me", !paranoidMode && rememberMe.isChecked)
                .put("character", charObj)
                .put("scenario", scenario.text.toString().trim())
                .put("scene_home", sceneHomeEt.text.toString().trim())
                .put("scene_doors", doorsEt.text.toString().trim())
                .put("ambience", ambienceEt.text.toString().trim())
                .put("interrupt_after", interrupt.progress)
                .put("third_mode", thirdModeValues[thirdModeSpin.selectedItemPosition.coerceIn(0, thirdModeValues.lastIndex)])
                .put("who_knows", whoKnowsEt.text.toString().trim())
                .put("risk", risk.progress)
                .put("register", registerValues[registerSpin.selectedItemPosition.coerceIn(0, registerValues.lastIndex)])
                .put("outfit_set", outfitValues[outfitSpin.selectedItemPosition.coerceIn(0, outfitValues.lastIndex)])
                .put("hair_state", hairStateValues[hairStateSpin.selectedItemPosition.coerceIn(0, hairStateValues.lastIndex)])
                .put("makeup_state", makeupValues[makeupSpin.selectedItemPosition.coerceIn(0, makeupValues.lastIndex)])
                .put("undress_order", undressEt.text.toString().trim())
                .put("prose_style", proseValues[proseSpin.selectedItemPosition.coerceIn(0, proseValues.lastIndex)])
                .put("pov", povValues[povSpin.selectedItemPosition.coerceIn(0, povValues.lastIndex)])
                .put("dialogue_only", dialogueOnlyCb.isChecked)
                .put("variants", variantsArr)
                .put("knowledge", knowledgeEt.text.toString().trim())
                .put("aliases", aliasesEt.text.toString().trim())
                .put("sources", sourcesEt.text.toString().trim())
                .put("arc", arcEt.text.toString().trim())
                .put("recap", recapEt.text.toString().trim())
                .put("bookmark", bookmarkEt.text.toString().trim())
                .put("intensity", intensity.progress)
                .put("pace", pace.progress)
                .put("temperature", 0.50 + tempSeek.progress / 100.0)
                .put("top_p", 0.60 + topPSeek.progress / 100.0)
                .put("repeat_penalty", 1.00 + repSeek.progress / 100.0)
                .put("lead_mode", cur.optString("lead_mode", "shared"))
                .put("reply_length", cur.optString("reply_length", ""))
                .put("spotlight", cur.optString("spotlight", ""))
                .put("second_waits", secondWaits.isChecked && waitTurnsSeek.progress > 0)
                .put("wait_turns", waitTurnsSeek.progress)
                .put("turn_order", if (turnOrderSpin.selectedItemPosition == 1) "alternate" else "both")
                .put("banter_volley", banterVolleyCb.isChecked)
                .put("backdrop_pic", roomBackdrop[0])
                .put("backdrops", JSONArray(backdropSet))
                .put("pics", JSONArray(picPaths))
                .put("picture", if (picPaths.isNotEmpty()) picPaths[0] else "")
            if (twoGirls.isChecked && name2.text.toString().trim().isNotEmpty()) {
                p.put("second", JSONObject()
                    .put("name", name2.text.toString().trim())
                    .put("relation", rel2Et.text.toString().trim())
                    .put("era_note", era2Et.text.toString().trim())
                    .put("address", addr2Et.text.toString().trim())
                    .put("preset", presetJoin(keys, preset2Checked))
                    .put("dynamic", dynamicValues[twoDynamic.selectedItemPosition.coerceIn(0, dynamicValues.lastIndex)])
                    .put("description", secDesc.text.toString().trim())
                    .put("unfiltered_model", secModelValues.getOrElse(secondModelSpin.selectedItemPosition) { "" })
                    .put("pics", JSONArray(picPaths2))
                    .put("picture", if (picPaths2.isNotEmpty()) picPaths2[0] else "")
                    .put("character", JSONObject()
                        .put("age", age2.text.toString().trim())
                        .put("country", country2.text.toString().trim())
                        .put("build", build2.text.toString().trim())
                        .put("hair", hair2.text.toString().trim())))
            }
            if (threeGirls.isChecked && twoGirls.isChecked && name3.text.toString().trim().isNotEmpty()) {
                p.put("third", JSONObject()
                    .put("name", name3.text.toString().trim())
                    .put("relation", rel3Et.text.toString().trim())
                    .put("era_note", era3Et.text.toString().trim())
                    .put("address", addr3Et.text.toString().trim())
                    .put("preset", presetJoin(keys, preset3Checked))
                    .put("dynamic", dynamicValues[threeDynamic.selectedItemPosition.coerceIn(0, dynamicValues.lastIndex)])
                    .put("description", desc3.text.toString().trim())
                    .put("unfiltered_model", thdModelValues.getOrElse(thirdModelSpin.selectedItemPosition) { "" })
                    .put("pics", JSONArray(picPaths3))
                    .put("picture", if (picPaths3.isNotEmpty()) picPaths3[0] else "")
                    .put("character", JSONObject()
                        .put("age", age3.text.toString().trim())
                        .put("country", country3.text.toString().trim())
                        .put("height", height3.text.toString().trim())
                        .put("build", build3.text.toString().trim())
                        .put("hair", hair3.text.toString().trim())
                        .put("skin", skin3.text.toString().trim())
                        .put("eyes", eyes3.text.toString().trim())
                        .put("kinks", kinks3.text.toString().trim())
                        .put("extras", extras3.text.toString().trim())))
            }
            fun saveTactic(obj: JSONObject?, spin: Spinner) {
                if (obj == null) return
                val name = PrivateTactics.nameAt(spin.selectedItemPosition)
                if (name.isEmpty()) { obj.remove("tactic"); obj.remove("tactic_note") }
                else { obj.put("tactic", name); obj.put("tactic_note", PrivateTactics.note(name)) }
            }
            saveTactic(p, tacticSpin)
            saveTactic(p.optJSONObject("second"), tactic2Spin)
            saveTactic(p.optJSONObject("third"), tactic3Spin)
            return p
        }

        val previewPromptBtn = Button(activity).apply {
            isAllCaps = false; text = "Inspect compiled prompt"
            setBackgroundResource(R.drawable.bg_pill_p)
            setTextColor(activity.getColor(R.color.pv_text))
            setOnClickListener { PrivateDiagnostics.openPromptInspectorDialog(activity, api, assemblePersona(), "") }
        }
        val qrShareBtn = Button(activity).apply {
            isAllCaps = false; text = "QR Card"
            setBackgroundResource(R.drawable.bg_pill_p)
            setTextColor(activity.getColor(R.color.pv_text))
            setOnClickListener { PrivateDocxTools.showPersonaQrDialog(activity, assemblePersona()) }
        }
        val exportDocxBtn = Button(activity).apply {
            isAllCaps = false; text = "Export .docx"
            setBackgroundResource(R.drawable.bg_pill_p)
            setTextColor(activity.getColor(R.color.pv_text))
            visibility = if (onExportDocx != null) View.VISIBLE else View.GONE
            setOnClickListener { onExportDocx?.invoke(assemblePersona()) }
        }
        val topToolsRow = LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL
            addView(previewPromptBtn); addView(qrShareBtn); addView(exportDocxBtn)
        }

        fun updateHealth() {
            val w = PrivateBubbleFormatter.validatePersonaHealth(assemblePersona())
            if (w.isEmpty()) healthBanner.visibility = View.GONE
            else {
                healthBanner.text = "\u26a0 " + w.joinToString("\n\u26a0 ")
                healthBanner.visibility = View.VISIBLE
            }
        }
        updateHealth()

        fun sectionHeader(title: String): TextView = TextView(activity).apply {
            text = title.uppercase()
            setTextColor(activity.getColor(R.color.pv_accent))
            textSize = 13f
            letterSpacing = 0.09f
            typeface = android.graphics.Typeface.DEFAULT_BOLD
            setPadding(0, (20 * activity.resources.displayMetrics.density).toInt(), 0, (6 * activity.resources.displayMetrics.density).toInt())
        }
        fun label(t: String) = TextView(activity).apply {
            text = t; setTextColor(activity.getColor(R.color.pv_text))
            setPadding(0, (8 * activity.resources.displayMetrics.density).toInt(), 0, 4)
        }

        val advBox = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            visibility = View.GONE
            addView(topToolsRow)
            addView(folderEt); addView(cardColorEt); addView(height); addView(skin)
            addView(label("Writing register"))
            addView(narration); addView(cadenceSpin); addView(styleCardSpin); addView(ratioSpin)
            addView(rememberMe); addView(memWeightSpin); addView(clearMemBtn)
            addView(loreTextEt); addView(pickLoreBtn)
            addView(label("Nudges & overrides"))
            addView(trigWarmEt); addView(trigTeaseEt); addView(bannedClichesEt)
            addView(secretTraitEt); addView(customRuleEt)
            addView(earnGateCb); addView(offerChoicesCb)
            addView(label("Intensity — soft ··· intense")); addView(intensity)
            addView(label("Pace — slow burn ··· straight to it")); addView(pace)
            addView(tempLabel); addView(tempSeek); addView(topPLabel); addView(topPSeek); addView(repLabel); addView(repSeek)
        }
        val advToggleBtn = Button(activity).apply {
            isAllCaps = false
            text = "⚙ Advanced style, memory & tuning ▾"
            setBackgroundResource(R.drawable.bg_pill_p)
            setTextColor(activity.getColor(R.color.pv_text_dim))
            setOnClickListener {
                val show = advBox.visibility != View.VISIBLE
                advBox.visibility = if (show) View.VISIBLE else View.GONE
                text = if (show) "⚙ Advanced style, memory & tuning ▴" else "⚙ Advanced style, memory & tuning ▾"
            }
        }

        val draftRow = LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL
            addView(draftBtn)
            addView(urlImportBtn)
        }

        val describeBtn = Button(activity).apply {
            isAllCaps = false; text = "✨ Describe from her pic"
            setBackgroundResource(R.drawable.bg_pill_p)
            setTextColor(activity.getColor(R.color.pv_accent))
            setOnClickListener {
                val path = picPaths.getOrNull(picIdx[0]).orEmpty()
                    .ifEmpty { cur.optString("picture").trim() }
                if (path.isEmpty() || !File(path).isFile) {
                    onStatus("Add a photo to her media first, then describe.")
                    return@setOnClickListener
                }
                val mime = when (File(path).extension.lowercase()) {
                    "png" -> "image/png"; "webp" -> "image/webp"; "gif" -> "image/gif"; "bmp" -> "image/bmp"
                    else -> "image/jpeg"
                }
                onStatus("Looking at her pic…")
                Thread {
                    val bytes = try { File(path).readBytes() } catch (_: Exception) { ByteArray(0) }
                    if (bytes.isEmpty()) { activity.runOnUiThread { onStatus("Couldn't read that pic.") }; return@Thread }
                    val b64 = android.util.Base64.encodeToString(bytes, android.util.Base64.NO_WRAP)
                    val r = api.call(
                        "/private/describe", "POST",
                        JSONObject().put("image_b64", b64).put("image_mime", mime), 300_000
                    )
                    val f = r?.optJSONObject("fields")
                    activity.runOnUiThread {
                        if (r?.optBoolean("ok") != true || f == null) {
                            onStatus("Describe failed${r?.optString("error")?.let { ": $it" } ?: "."}")
                            return@runOnUiThread
                        }
                        fun putField(et: EditText, key: String) {
                            val v = f.optString(key).trim()
                            if (v.isNotEmpty() && et.text.toString().trim().isEmpty()) et.setText(v)
                        }
                        putField(hair, "hair"); putField(eyes, "eyes"); putField(skin, "skin"); putField(build, "build")
                        val looks = f.optString("looks").trim()
                        if (looks.isNotEmpty()) {
                            val existing = extras.text.toString().trim()
                            if (!existing.contains(looks.take(24), true)) {
                                extras.setText(if (existing.isEmpty()) looks else "$existing\n$looks")
                            }
                        }
                        onStatus("Filled what it could see — check and tweak, then Save.")
                    }
                }.start()
            }
        }
        val herHead = sectionHeader("Who she is (floor 6+)")
        val sceneHead = sectionHeader("Scene & setup (place, outfit, premise)")
        val castHead = sectionHeader("Cast (2 or 3 women)")
        val mediaHead = sectionHeader("Photos, GIFs & Clips")
        var scrollRef: ScrollView? = null
        fun jumpTo(v: View) {
            scrollRef?.post { scrollRef?.smoothScrollTo(0, (v.top - (12 * activity.resources.displayMetrics.density)).toInt()) }
        }
        fun tabBtn(label: String, target: () -> View) = Button(activity).apply {
            isAllCaps = false; text = label; textSize = 11f
            setBackgroundResource(R.drawable.bg_pill_p)
            setTextColor(activity.getColor(R.color.pv_text_dim))
            setOnClickListener { jumpTo(target()) }
        }
        val tabRow = LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL
            addView(tabBtn("Her") { herHead })
            addView(tabBtn("Scene") { sceneHead })
            addView(tabBtn("Cast") { castHead })
            addView(tabBtn("Media") { mediaHead })
        }
        val inner = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(44, 16, 44, 16)
            addView(draftRow)
            addView(healthBanner)
            addView(herHead)
            addView(tabRow)
            addView(name); addView(kinshipRow); addView(relatedToEt)
            addView(presetBtn); addView(label("Tone / personality (→ overrides the global mood)")); addView(tacticSpin)
            addView(traitWeightsEt); addView(ticsEt)
            addView(desc)
            addView(age); addView(quickAgeRow); addView(eraBtn); addView(country); addView(build); addView(hair); addView(eyes); addView(voiceTexture); addView(dialectSpin)
            addView(describeBtn)
            addView(kinks); addView(extras)
            addView(unfiltered); addView(unfilteredModelSpin)
            addView(sceneHead)
            addView(label("The house — who is home, where")); addView(sceneHomeEt); addView(parentsOutBtn)
            addView(doorsEt); addView(ambienceEt); addView(thirdModeSpin)
            addView(label("Interruption after N turns (0 = off)")); addView(interrupt)
            addView(label("Risk of being caught — safe ··· any second")); addView(risk)
            addView(whoKnowsEt); addView(registerSpin); addView(outfitSpin)
            addView(hairStateSpin); addView(makeupSpin); addView(undressEt)
            addView(proseSpin); addView(povSpin); addView(dialogueOnlyCb)
            addView(knowledgeEt); addView(aliasesEt); addView(sourcesEt); addView(arcEt); addView(recapEt); addView(bookmarkEt)
            addView(startersBtn)
            addView(scenario); addView(howMetEt); addView(hardNoEt)
            addView(castHead)
            addView(castPresetRow)
            addView(twoGirls); addView(linkGirl2Btn); addView(secondWaits); addView(waitTurnsLbl); addView(waitTurnsSeek); addView(turnOrderSpin); addView(banterVolleyCb); addView(twoDynamic)
            addView(name2); addView(rel2Et); addView(addr2Et); addView(era2Et); addView(preset2); addView(tactic2Spin); addView(age2); addView(country2); addView(build2); addView(hair2); addView(secDesc); addView(secondModelSpin)
            addView(threeGirls); addView(linkGirl3Btn); addView(groupDynamicsEt); addView(name3); addView(rel3Et); addView(addr3Et); addView(era3Et); addView(preset3); addView(tactic3Spin); addView(threeDynamic)
            addView(age3); addView(country3); addView(build3); addView(hair3); addView(g3MoreBtn); addView(g3MoreBox); addView(thirdModelSpin)
            addView(mediaHead)
            addView(label("Main girl media (tap to flip through, long-press for main, Main button to pick)")); addView(photoRow); addView(roomBackdropBtn); addView(backdropSetBtn)
            addView(label("Second girl media")); addView(photoRow2)
            addView(label("Third girl media")); addView(photoRow3)
            addView(advToggleBtn)
            addView(advBox)
        }

        val dlgBuilder = AlertDialog.Builder(activity)
            .setTitle(if (index < 0) "New persona" else "Edit persona")
            .setView(ScrollView(activity).apply { scrollRef = this; addView(inner) })
            .setPositiveButton("Save") { _, _ ->
                val (p, _) = PrivatePersonaParser.reconcilePersonaJson(assemblePersona())
                val at = if (index < 0) list.length() else index
                onSave(p, at)
            }
            .setNegativeButton("Cancel", null)
        if (index >= 0) {
            dlgBuilder.setNeutralButton("Clone girl") { _, _ ->
                val copy = JSONObject(assemblePersona().toString())
                copy.put("name", copy.optString("name", "Girl") + " (Copy)")
                onClone(copy)
            }
        }
        dlgBuilder.show()
    }
}
