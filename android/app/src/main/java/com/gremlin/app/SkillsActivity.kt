package com.gremlin.app

import android.graphics.Color
import android.os.Bundle
import android.text.Editable
import android.text.TextWatcher
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import com.google.android.material.snackbar.Snackbar

/**
 * Inspector and safe scrapper for Magic's YAML skill cards (`data/skills/`).
 * Shows passed/failed/draft status pills, expandable rule content, 1-tap Scrap
 * with 5-second Undo Snackbar, and bulk Scrap Failed cleanup.
 */
class SkillsActivity : AppCompatActivity() {

    private lateinit var client: MagicClient
    private lateinit var statusLabel: TextView
    private lateinit var scrapFailedBtn: Button
    private lateinit var filterAllBtn: Button
    private lateinit var filterPassedBtn: Button
    private lateinit var filterFailedBtn: Button
    private lateinit var filterDraftBtn: Button
    private lateinit var searchInput: EditText
    private lateinit var recycler: RecyclerView
    private lateinit var rootView: View

    private var activeFilter = "all"
    private var currentQuery = ""
    private var currentItems = mutableListOf<SkillCardItem>()
    private var currentCounts = SkillsCounts(0, 0, 0, 0, 0)
    private val expandedIds = HashSet<String>()
    private lateinit var adapter: SkillAdapter

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_skills)

        client = MagicClient(getSharedPreferences("magic_prefs", MODE_PRIVATE), applicationContext)
        rootView = findViewById(R.id.skills_root)
        statusLabel = findViewById(R.id.skills_status_label)
        scrapFailedBtn = findViewById(R.id.skills_scrap_failed_btn)
        filterAllBtn = findViewById(R.id.skills_filter_all)
        filterPassedBtn = findViewById(R.id.skills_filter_passed)
        filterFailedBtn = findViewById(R.id.skills_filter_failed)
        filterDraftBtn = findViewById(R.id.skills_filter_draft)
        searchInput = findViewById(R.id.skills_search_input)
        recycler = findViewById(R.id.skills_recycler)

        findViewById<Button>(R.id.skills_back_btn).setOnClickListener { finish() }
        findViewById<Button>(R.id.skills_new_btn).setOnClickListener { showCreateSkillDialog() }

        adapter = SkillAdapter()
        recycler.layoutManager = LinearLayoutManager(this)
        recycler.adapter = adapter

        val chips = listOf(
            "all" to filterAllBtn,
            "passed" to filterPassedBtn,
            "failed" to filterFailedBtn,
            "draft" to filterDraftBtn,
        )
        for ((statusKey, btn) in chips) {
            btn.setOnClickListener {
                activeFilter = statusKey
                styleChips()
                loadSkills()
            }
        }

        searchInput.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) {}
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) {}
            override fun afterTextChanged(s: Editable?) {
                val q = s?.toString()?.trim().orEmpty()
                if (q != currentQuery) {
                    currentQuery = q
                    loadSkills()
                }
            }
        })

        scrapFailedBtn.setOnClickListener { confirmScrapFailed() }

        styleChips()
        loadSkills()
    }

    private fun showCreateSkillDialog() {
        val pad = (16 * resources.displayMetrics.density).toInt()
        val gap = (10 * resources.displayMetrics.density).toInt()

        val titleInput = EditText(this).apply {
            hint = "Title (e.g. verify-gradle-build)"
            setSingleLine(true)
        }
        val purposeInput = EditText(this).apply {
            hint = "Purpose (one-line summary)"
            setSingleLine(true)
        }
        val triggerInput = EditText(this).apply {
            hint = "When to use (optional trigger)"
            setSingleLine(true)
        }
        val stepsInput = EditText(this).apply {
            hint = "Steps / procedure (one per line)"
            minLines = 3
            maxLines = 7
        }
        val activeCheck = CheckBox(this).apply {
            text = "Activate immediately (Passed)"
            isChecked = true
        }

        fun lp(): LinearLayout.LayoutParams = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT
        ).apply { bottomMargin = gap }

        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, pad, pad, pad / 2)
            addView(titleInput, lp())
            addView(purposeInput, lp())
            addView(triggerInput, lp())
            addView(stepsInput, lp())
            addView(activeCheck)
        }
        val scroll = ScrollView(this).apply { addView(box) }

        val dlg = AlertDialog.Builder(this)
            .setTitle("New Skill Card")
            .setView(scroll)
            .setPositiveButton("Create", null)
            .setNegativeButton("Cancel", null)
            .create()

        dlg.setOnShowListener {
            dlg.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
                val title = titleInput.text?.toString()?.trim().orEmpty()
                val purpose = purposeInput.text?.toString()?.trim().orEmpty()
                val trigger = triggerInput.text?.toString()?.trim().orEmpty()
                val steps = stepsInput.text?.toString()?.trim().orEmpty()
                if (purpose.isEmpty() && steps.isEmpty()) {
                    Toast.makeText(this, "Enter a purpose or steps for the skill", Toast.LENGTH_SHORT).show()
                    return@setOnClickListener
                }
                val statusVal = if (activeCheck.isChecked) "active" else "draft"
                dlg.dismiss()
                statusLabel.text = "Creating skill card..."
                Thread {
                    val (created, err) = client.createSkill(
                        title = title,
                        purpose = purpose,
                        triggerWhen = trigger,
                        stepsText = steps,
                        status = statusVal,
                    )
                    runOnUiThread {
                        if (created == null) {
                            Toast.makeText(this, err ?: "Failed to create skill", Toast.LENGTH_SHORT).show()
                            loadSkills()
                            return@runOnUiThread
                        }
                        val (skill, counts) = created
                        updateCountLabels(counts)
                        Toast.makeText(this, "Created '${skill.title}' (${skill.status.uppercase()})", Toast.LENGTH_SHORT).show()
                        loadSkills()
                    }
                }.start()
            }
        }
        dlg.show()
    }

    private fun styleChips() {
        val map = listOf(
            "all" to filterAllBtn,
            "passed" to filterPassedBtn,
            "failed" to filterFailedBtn,
            "draft" to filterDraftBtn,
        )
        for ((key, btn) in map) {
            val sel = key == activeFilter
            btn.setBackgroundResource(if (sel) R.drawable.bg_btn_primary else R.drawable.bg_btn)
            btn.alpha = if (sel) 1.0f else 0.72f
        }
    }

    private fun updateCountLabels(c: SkillsCounts) {
        currentCounts = c
        filterAllBtn.text = "All (${c.all})"
        filterPassedBtn.text = "Passed (${c.passed})"
        filterFailedBtn.text = "Failed (${c.failed})"
        filterDraftBtn.text = "Draft (${c.draft})"
        if (c.failed > 0) {
            scrapFailedBtn.text = "Scrap Failed (${c.failed})"
            scrapFailedBtn.visibility = View.VISIBLE
            scrapFailedBtn.isEnabled = true
        } else {
            scrapFailedBtn.visibility = View.GONE
            scrapFailedBtn.isEnabled = false
        }
    }

    private fun loadSkills() {
        statusLabel.text = "Loading skill cards..."
        val fStatus = activeFilter
        val fQuery = currentQuery
        Thread {
            val (res, err) = client.getSkills(fStatus, fQuery)
            runOnUiThread {
                if (res == null) {
                    statusLabel.text = err ?: "Couldn't load skill cards"
                    return@runOnUiThread
                }
                updateCountLabels(res.counts)
                currentItems.clear()
                currentItems.addAll(res.items)
                adapter.notifyDataSetChanged()
                statusLabel.text = "${res.items.size} card(s) shown · ${res.counts.trashed} in trash"
            }
        }.start()
    }

    private fun scrapOne(item: SkillCardItem, position: Int) {
        Thread {
            val (counts, err) = client.scrapSkill(item.id)
            runOnUiThread {
                if (counts == null) {
                    Toast.makeText(this, err ?: "Scrap failed", Toast.LENGTH_SHORT).show()
                    return@runOnUiThread
                }
                val idx = currentItems.indexOfFirst { it.id == item.id }
                if (idx >= 0) {
                    currentItems.removeAt(idx)
                    adapter.notifyItemRemoved(idx)
                } else if (position in currentItems.indices) {
                    currentItems.removeAt(position)
                    adapter.notifyItemRemoved(position)
                }
                updateCountLabels(counts)
                statusLabel.text = "${currentItems.size} card(s) shown · ${counts.trashed} in trash"
                Snackbar.make(rootView, "Scrapped '${item.title}'", 5000)
                    .setAction("UNDO") {
                        Thread {
                            val (rCounts, rErr) = client.restoreSkill(item.id)
                            runOnUiThread {
                                if (rCounts != null) {
                                    updateCountLabels(rCounts)
                                    loadSkills()
                                } else {
                                    Toast.makeText(this, rErr ?: "Restore failed", Toast.LENGTH_SHORT).show()
                                }
                            }
                        }.start()
                    }
                    .show()
            }
        }.start()
    }

    private fun confirmScrapFailed() {
        val n = currentCounts.failed
        if (n <= 0) return
        AlertDialog.Builder(this)
            .setTitle("Scrap Failed Skill Cards?")
            .setMessage("Move all $n failed/deprecated skill cards into data/skills/.trash/?")
            .setPositiveButton("Scrap $n") { _, _ ->
                scrapFailedBtn.isEnabled = false
                statusLabel.text = "Scrapping $n failed cards..."
                Thread {
                    val (res, err) = client.scrapFailedSkills()
                    runOnUiThread {
                        if (res == null) {
                            Toast.makeText(this, err ?: "Bulk scrap failed", Toast.LENGTH_SHORT).show()
                            scrapFailedBtn.isEnabled = true
                            return@runOnUiThread
                        }
                        val (scrappedCount, counts) = res
                        updateCountLabels(counts)
                        Toast.makeText(this, "Moved $scrappedCount failed card(s) to trash", Toast.LENGTH_SHORT).show()
                        loadSkills()
                    }
                }.start()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private inner class SkillAdapter : RecyclerView.Adapter<SkillAdapter.VH>() {

        inner class VH(v: View) : RecyclerView.ViewHolder(v) {
            val title: TextView = v.findViewById(R.id.skill_item_title)
            val statusPill: TextView = v.findViewById(R.id.skill_item_status_pill)
            val scrapBtn: Button = v.findViewById(R.id.skill_item_scrap_btn)
            val meta: TextView = v.findViewById(R.id.skill_item_meta)
            val preview: TextView = v.findViewById(R.id.skill_item_preview)
            val content: TextView = v.findViewById(R.id.skill_item_content)
        }

        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): VH {
            val v = LayoutInflater.from(parent.context).inflate(R.layout.item_skill_card, parent, false)
            return VH(v)
        }

        override fun getItemCount(): Int = currentItems.size

        override fun onBindViewHolder(h: VH, position: Int) {
            val item = currentItems[position]
            h.title.text = item.title
            val (labelText, pillColor) = when (item.status) {
                "passed" -> "PASSED" to Color.parseColor("#35F0C0")
                "failed" -> "FAILED" to Color.parseColor("#FF6B8A")
                else -> "DRAFT" to Color.parseColor("#FFC24B")
            }
            h.statusPill.text = labelText
            h.statusPill.setTextColor(pillColor)

            val recordPart = if (item.passCount > 0 || item.failCount > 0) {
                " · ${item.passCount}W/${item.failCount}L"
            } else {
                ""
            }
            val scorePart = if (item.score != null) " · avg ${item.score}" else ""
            val rawPart = if (item.rawStatus.isNotEmpty()) " (${item.rawStatus})" else ""
            h.meta.text = "${item.category} · ${item.chars} chars$recordPart$scorePart$rawPart"
            h.preview.text = item.preview

            val expanded = expandedIds.contains(item.id)
            h.content.visibility = if (expanded) View.VISIBLE else View.GONE
            if (expanded) h.content.text = item.content

            h.itemView.setOnClickListener {
                if (expandedIds.contains(item.id)) expandedIds.remove(item.id) else expandedIds.add(item.id)
                val pos = h.adapterPosition
                if (pos != RecyclerView.NO_POSITION) notifyItemChanged(pos)
            }

            h.scrapBtn.setOnClickListener {
                val pos = h.adapterPosition
                scrapOne(item, if (pos != RecyclerView.NO_POSITION) pos else position)
            }
        }
    }
}
