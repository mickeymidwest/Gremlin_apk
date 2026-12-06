package com.gremlin.app.local

import android.app.AlertDialog
import android.text.InputType
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Spinner
import android.widget.TextView
import android.widget.Toast
import org.json.JSONArray
import org.json.JSONObject

/**
 * Homemade Story & Scenario Upload Studio (#231-265, #495):
 * upload .docx/.txt/.md stories or homemade scenes, split into Acts/Scenes,
 * bind roles dynamically to Girl 1/2/3 from saved roster, choose Act-Out vs Remix mode,
 * convert live chat sessions into reusable story templates, and export/import bundles.
 */
object PrivateStoryStudio {

    fun openStudioDialog(
        activity: PrivateChatActivity,
        api: PrivateApiClient,
        personas: JSONArray,
        activePersona: JSONObject?,
        onLaunchUploadFile: ((title: String, extractedText: String) -> Unit) -> Unit,
        onExportBlankTemplate: () -> Unit,
        onActSessionStarted: (JSONObject) -> Unit,
        onStatus: (String) -> Unit
    ) {
        val d = activity.resources.displayMetrics.density
        val box = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            val p = (16 * d).toInt(); setPadding(p, p / 2, p, p / 2)
        }
        var studioDlg: AlertDialog? = null
        val filterEt = EditText(activity).apply { hint = "Filter uploaded stories (title, folder, tag)…" }
        val uploadFileBtn = Button(activity).apply {
            text = "📄 Upload .docx / .txt / .md Story"; isAllCaps = false
            setOnClickListener {
                onLaunchUploadFile { fn, txt ->
                    openStoryEditorDialog(activity, api, fn, txt, null, onStatus)
                }
            }
        }
        val urlStoryBtn = Button(activity).apply {
            text = "🌐 Import Story from URL (Nifty etc.)"; isAllCaps = false
            setOnClickListener {
                val et = EditText(activity).apply {
                    hint = "Story page URL, e.g. https://www.nifty.org/nifty/lesbian/incest/…"
                    inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
                }
                AlertDialog.Builder(activity).setTitle("Import Story from URL").setView(et)
                    .setPositiveButton("Fetch") { _, _ ->
                        val url = et.text.toString().trim()
                        if (url.isEmpty()) return@setPositiveButton
                        onStatus("Fetching story…")
                        Thread {
                            val page = try { PrivateUrlImporter.fetchStoryFromUrl(url) } catch (_: Exception) { null }
                            activity.runOnUiThread {
                                if (page == null || page.storyText.isBlank()) {
                                    onStatus("Couldn't read a story at that URL.")
                                } else {
                                    openStoryEditorDialog(
                                        activity, api,
                                        page.title.ifBlank { "Imported Story" },
                                        page.storyText.take(18000), null, onStatus
                                    )
                                }
                            }
                        }.start()
                    }
                    .setNegativeButton("Cancel", null)
                    .show()
            }
        }
        val pasteBtn = Button(activity).apply {
            text = "✍ Write / Paste Homemade Scene"; isAllCaps = false
            setOnClickListener { openStoryEditorDialog(activity, api, "", "", null, onStatus) }
        }
        val templateBtn = Button(activity).apply {
            text = "📥 Export Blank Homemade Story .docx Template"; isAllCaps = false
            setOnClickListener { onExportBlankTemplate() }
        }
        val saveFromChatBtn = Button(activity).apply {
            text = "♻ Convert Current Live Chat → Homemade Story"; isAllCaps = false
            setOnClickListener {
                val et = EditText(activity).apply { hint = "Template title" }
                AlertDialog.Builder(activity).setTitle("Convert Live Chat to Story").setView(et)
                    .setPositiveButton("Convert") { _, _ ->
                        val t = et.text.toString().trim().ifEmpty { "Homemade Scene" }
                        Thread {
                            val r = api.call("/private/stories/from_session", "POST", JSONObject().put("title", t))
                            activity.runOnUiThread {
                                val msg = if (r?.optBoolean("ok") == true) "Saved \"$t\" into Story Studio!" else "Need at least 1 exchange first."
                                Toast.makeText(activity, msg, Toast.LENGTH_SHORT).show()
                                onStatus(msg)
                            }
                        }.start()
                    }.setNegativeButton("Cancel", null).show()
            }
        }
        val browseBtn = Button(activity).apply {
            text = "▶ Browse & Act Out Uploaded Stories"; isAllCaps = false
            setOnClickListener {
                val q = filterEt.text.toString().trim()
                val qs = if (q.isEmpty()) "" else "?q=" + android.net.Uri.encode(q)
                onStatus("Loading Story Library…")
                Thread {
                    val r = api.call("/private/stories$qs", "GET", null)
                    val arr = r?.optJSONArray("stories") ?: JSONArray()
                    activity.runOnUiThread {
                        if (r == null) {
                            val msg = "Couldn't reach desktop to load stories."
                            Toast.makeText(activity, msg, Toast.LENGTH_SHORT).show()
                            onStatus(msg)
                            return@runOnUiThread
                        }
                        if (arr.length() == 0) {
                            val msg = "No uploaded stories yet — upload a .docx or paste one below."
                            Toast.makeText(activity, msg, Toast.LENGTH_SHORT).show()
                            onStatus(msg)
                            return@runOnUiThread
                        }
                        val labels = Array(arr.length()) { i ->
                            val o = arr.getJSONObject(i)
                            val acts = o.optJSONArray("acts")?.length() ?: 1
                            "${o.optString("title")} [${o.optString("folder", "Homemade")}] · $acts act(s)"
                        }
                        var libDlg: AlertDialog? = null
                        libDlg = AlertDialog.Builder(activity).setTitle("Story Library (${arr.length()})")
                            .setItems(labels) { _, which ->
                                openStoryActionDialog(
                                    activity, api, arr.getJSONObject(which), personas, activePersona,
                                    onActSessionStarted = { res ->
                                        libDlg?.dismiss()
                                        studioDlg?.dismiss()
                                        onActSessionStarted(res)
                                    },
                                    onStatus = onStatus
                                )
                            }.setNegativeButton("Close", null).show()
                    }
                }.start()
            }
        }
        box.addView(filterEt); box.addView(browseBtn); box.addView(uploadFileBtn); box.addView(urlStoryBtn); box.addView(pasteBtn); box.addView(saveFromChatBtn); box.addView(templateBtn)
        studioDlg = AlertDialog.Builder(activity).setTitle("Homemade Story & Scene Studio")
            .setView(ScrollView(activity).apply { addView(box) })
            .setNegativeButton("Close", null).show()
    }

    fun openStoryEditorDialog(
        activity: PrivateChatActivity,
        api: PrivateApiClient,
        initTitle: String,
        initText: String,
        existing: JSONObject?,
        onStatus: (String) -> Unit
    ) {
        val d = activity.resources.displayMetrics.density
        val box = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            val p = (16 * d).toInt(); setPadding(p, p / 2, p, 0)
        }
        val titleEt = EditText(activity).apply { hint = "Story title"; setText(existing?.optString("title") ?: initTitle) }
        val folderEt = EditText(activity).apply { hint = "Folder (e.g. Cabin, Office, 3-Girl)"; setText(existing?.optString("folder") ?: "Homemade") }
        val slot1Et = EditText(activity).apply { hint = "Name in story for Girl 1 (optional replace)"; setText(existing?.optJSONObject("cast_slots")?.optString("slot1") ?: "Heroine") }
        val slot2Et = EditText(activity).apply { hint = "Name in story for Girl 2 (optional)"; setText(existing?.optJSONObject("cast_slots")?.optString("slot2") ?: "") }
        val modes = arrayOf("Interactive Remix (improvise from script)", "Faithful Act-Out (stick to story beats)", "Director Checkpoints (pause between beats)")
        val modeVals = arrayOf("remix", "faithful", "checkpoint")
        val modeSpin = Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_dropdown_item, modes)
            setSelection(modeVals.indexOf(existing?.optString("act_mode") ?: "remix").coerceAtLeast(0))
        }
        val textEt = EditText(activity).apply {
            hint = "Paste story text (use '### Act 1' or blank lines between acts, {{girl1}}, {{girl2}}, {{room}} macros supported)"
            minLines = 7
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_MULTI_LINE or InputType.TYPE_TEXT_FLAG_CAP_SENTENCES
            setText(existing?.optString("text") ?: initText)
        }
        box.addView(titleEt); box.addView(folderEt); box.addView(slot1Et); box.addView(slot2Et); box.addView(modeSpin); box.addView(textEt)
        AlertDialog.Builder(activity).setTitle(if (existing == null) "Upload / Save Story" else "Edit Story")
            .setView(ScrollView(activity).apply { addView(box) })
            .setPositiveButton("Save Story") { _, _ ->
                val body = JSONObject()
                    .put("title", titleEt.text.toString().trim().ifEmpty { "Homemade Scene" })
                    .put("folder", folderEt.text.toString().trim().ifEmpty { "Homemade" })
                    .put("act_mode", modeVals[modeSpin.selectedItemPosition])
                    .put("text", textEt.text.toString().trim())
                    .put("cast_slots", JSONObject().put("slot1", slot1Et.text.toString().trim()).put("slot2", slot2Et.text.toString().trim()))
                Thread {
                    val r = api.call("/private/stories", "POST", body)
                    activity.runOnUiThread {
                        onStatus(if (r?.optBoolean("ok") == true) "Story uploaded into Studio." else "Couldn't save story.")
                    }
                }.start()
            }
            .setNegativeButton("Cancel", null).show()
    }

    private fun openStoryActionDialog(
        activity: PrivateChatActivity,
        api: PrivateApiClient,
        story: JSONObject,
        personas: JSONArray,
        activePersona: JSONObject?,
        onActSessionStarted: (JSONObject) -> Unit,
        onStatus: (String) -> Unit
    ) {
        val title = story.optString("title")
        val acts = story.optJSONArray("acts") ?: JSONArray()
        val setup = story.optJSONObject("setup") ?: JSONObject()
        val roomHint = setup.optString("room").takeIf { it.isNotEmpty() }?.let { "\nSuggested room: $it" }.orEmpty()
        val opts = arrayOf(
            "▶ Act out from Scene 1 (current cast)",
            "🎯 Pick specific Act / Scene to start from (${acts.length()} acts)",
            "👧 Audition / pick different girl(s) for this story…",
            "✏ Edit uploaded text / cast slots",
            "🗑 Delete story"
        )
        AlertDialog.Builder(activity)
            .setTitle("$title (${story.optString("act_mode", "remix")})$roomHint")
            .setItems(opts) { _, w ->
                when (w) {
                    0 -> launchStoryAct(activity, api, title, 0, activePersona, onActSessionStarted, onStatus)
                    1 -> {
                        val actTitles = Array(acts.length().coerceAtLeast(1)) { i ->
                            if (i < acts.length()) "${i + 1}. ${acts.getJSONObject(i).optString("title")}" else "Scene 1"
                        }
                        AlertDialog.Builder(activity).setTitle("Start which Act?")
                            .setItems(actTitles) { _, aw ->
                                launchStoryAct(activity, api, title, aw, activePersona, onActSessionStarted, onStatus)
                            }.show()
                    }
                    2 -> {
                        if (personas.length() == 0) { onStatus("Create a girl first."); return@setItems }
                        val names = Array(personas.length()) { personas.getJSONObject(it).optString("name", "Girl ${it + 1}") }
                        AlertDialog.Builder(activity).setTitle("Cast who as Heroine?")
                            .setItems(names) { _, pw ->
                                launchStoryAct(activity, api, title, 0, personas.getJSONObject(pw), onActSessionStarted, onStatus)
                            }.show()
                    }
                    3 -> openStoryEditorDialog(activity, api, title, "", story, onStatus)
                    else -> Thread {
                        api.call("/private/stories/delete", "POST", JSONObject().put("title", title))
                        activity.runOnUiThread { onStatus("Deleted \"$title\".") }
                    }.start()
                }
            }.setNegativeButton("Close", null).show()
    }

    private fun launchStoryAct(
        activity: PrivateChatActivity,
        api: PrivateApiClient,
        title: String,
        actIdx: Int,
        persona: JSONObject?,
        onActSessionStarted: (JSONObject) -> Unit,
        onStatus: (String) -> Unit
    ) {
        onStatus("Casting \"$title\"…")
        Thread {
            val req = JSONObject().put("title", title).put("act_idx", actIdx)
            if (persona != null) req.put("persona", persona)
            val r = api.call("/private/stories/act", "POST", req)
            activity.runOnUiThread {
                if (r?.optBoolean("ok") == true) {
                    if (persona != null) r.put("cast_name", persona.optString("name"))
                    onActSessionStarted(r)
                } else {
                    val msg = r?.optCleanString("error")?.ifEmpty { "Couldn't launch story act." } ?: "Couldn't launch story act — check desktop."
                    Toast.makeText(activity, msg, Toast.LENGTH_SHORT).show()
                    onStatus(msg)
                }
            }
        }.start()
    }

    fun buildBlankStoryTemplateLines(): List<String> = listOf(
        "Title: Late Night Cabin Storm",
        "Folder: Homemade",
        "Act 1: Arrival",
        "{{girl1}} shakes rain from her coat and locks the heavy oak door behind you.",
        "She sets down {{prop}} beside {{room}}.",
        "",
        "Act 2: Turning Up the Heat",
        "{{girl1}} steps within arm's reach, letting the silence stretch before issuing a dare.",
        "",
        "(Tip: Upload this .docx via Story Studio to automatically map Girl 1/2/3 & props!)"
    )
}
