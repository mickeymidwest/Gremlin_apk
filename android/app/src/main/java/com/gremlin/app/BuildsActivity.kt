package com.gremlin.app

import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.ImageButton
import android.widget.LinearLayout
import android.widget.ListView
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.FileProvider
import com.google.android.material.snackbar.Snackbar

/**
 * Desktop Builds: everything Magic built on the desktop (APKs, scripts,
 * projects), listed newest-first. Tap a row to install an APK or download a
 * file/zip; use row trash, Keep Latest, or Clear All to clean up old builds
 * on the desktop (plus cached phone APKs on bulk cleanup).
 */
class BuildsActivity : AppCompatActivity() {

    companion object {
        const val EXTRA_HIVE_BUILD_NAME = "hive_build_name"
        const val EXTRA_HIVE_BUILD_GOAL = "hive_build_goal"
    }

    private lateinit var rootView: View
    private lateinit var client: MagicClient
    private lateinit var status: TextView
    private lateinit var actionsRow: View
    private lateinit var keepLatestBtn: Button
    private lateinit var clearAllBtn: Button
    private lateinit var list: ListView
    private var builds: List<BuildInfo> = emptyList()
    private var pending: BuildInfo? = null
    private var mutating: Boolean = false

    private val saveLauncher =
        registerForActivityResult(ActivityResultContracts.CreateDocument("application/octet-stream")) { uri ->
            val b = pending; pending = null
            if (uri == null || b == null) return@registerForActivityResult
            val raw = b.singleFile.isNotEmpty()
            status.text = "Downloading ${b.name}…"
            Thread {
                val err = try {
                    contentResolver.openOutputStream(uri)?.use { out ->
                        client.downloadBuild(b.name, out, raw = raw)
                    } ?: "Couldn't open the file you picked"
                } catch (e: Exception) { "Save failed: ${e.message}" }
                runOnUiThread {
                    status.text = if (err == null) "Saved." else err
                }
            }.start()
        }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_builds)
        title = "Desktop Builds"
        rootView = findViewById(R.id.builds_root)
        client = MagicClient(getSharedPreferences("magic_prefs", MODE_PRIVATE), applicationContext)
        status = findViewById(R.id.builds_status)
        actionsRow = findViewById(R.id.builds_actions_row)
        keepLatestBtn = findViewById(R.id.builds_keep_latest_btn)
        clearAllBtn = findViewById(R.id.builds_clear_all_btn)
        list = findViewById(R.id.builds_list)

        findViewById<Button>(R.id.builds_back_btn).setOnClickListener {
            finish()
        }

        findViewById<Button>(R.id.builds_new_build_btn).setOnClickListener {
            if (!mutating) showNewHiveBuildDialog()
        }

        keepLatestBtn.setOnClickListener {
            if (!mutating && builds.size > 1) {
                confirmKeepLatest()
            }
        }

        clearAllBtn.setOnClickListener {
            if (!mutating && builds.isNotEmpty()) {
                confirmClearAll()
            }
        }

        list.setOnItemClickListener { _, _, pos, _ ->
            if (mutating) return@setOnItemClickListener
            val b = builds.getOrNull(pos) ?: return@setOnItemClickListener
            if (b.tooBig) {
                status.text = "${b.name} is too big to download over this link."
                return@setOnItemClickListener
            }
            when {
                b.isApk -> installApk(b)
                b.singleFile.isNotEmpty() -> { pending = b; saveLauncher.launch(b.singleFile) }
                else -> { pending = b; saveLauncher.launch("${b.name}.zip") }
            }
        }
        refresh()
    }

    private fun setMutatingState(busy: Boolean) {
        mutating = busy
        updateActionButtons()
    }

    private fun updateActionButtons() {
        if (builds.isEmpty()) {
            actionsRow.visibility = View.GONE
            return
        }
        actionsRow.visibility = View.VISIBLE
        val canKeepLatest = !mutating && builds.size > 1
        keepLatestBtn.isEnabled = canKeepLatest
        keepLatestBtn.alpha = if (canKeepLatest) 1.0f else 0.45f
        val olderCount = (builds.size - 1).coerceAtLeast(0)
        keepLatestBtn.text = if (olderCount > 0) "Keep Latest ($olderCount old)" else "Keep Latest"

        clearAllBtn.isEnabled = !mutating
        clearAllBtn.alpha = if (!mutating) 1.0f else 0.45f
        clearAllBtn.text = "Clear All (${builds.size})"
    }

    private fun confirmDeleteSingle(b: BuildInfo) {
        val sizeStr = BuildsJsonParser.formatBytes(b.sizeBytes)
        AlertDialog.Builder(this)
            .setTitle("Delete ${b.name}?")
            .setMessage("Remove ${b.name} ($sizeStr) from Desktop Builds?")
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Delete") { _, _ ->
                performDeleteSingle(b)
            }
            .show()
    }

    private fun performDeleteSingle(b: BuildInfo) {
        setMutatingState(true)
        status.text = "Deleting ${b.name}…"
        Thread {
            val res = client.deleteBuild(b.id)
            runOnUiThread {
                setMutatingState(false)
                if (!res.ok) {
                    val msg = res.error ?: "Delete failed"
                    status.text = msg
                    Toast.makeText(this, msg, Toast.LENGTH_SHORT).show()
                    return@runOnUiThread
                }
                applyBuildsList(res.builds)
                val summary = "Deleted ${b.name} • Freed ${BuildsJsonParser.formatBytes(res.freedBytes)}"
                Snackbar.make(rootView, summary, Snackbar.LENGTH_SHORT).show()
            }
        }.start()
    }

    private fun confirmKeepLatest() {
        val olderCount = (builds.size - 1).coerceAtLeast(0)
        if (olderCount <= 0) return
        val newest = builds.first()
        val olderBytes = builds.drop(1).sumOf { it.sizeBytes.coerceAtLeast(0L) }
        val sizeStr = BuildsJsonParser.formatBytes(olderBytes)
        val noun = if (olderCount == 1) "older build" else "older builds"
        AlertDialog.Builder(this)
            .setTitle("Keep Latest Build?")
            .setMessage(
                "Delete $olderCount $noun (~$sizeStr) on desktop, clean cached phone APKs, " +
                    "and keep the newest build (${newest.name})?"
            )
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Keep Latest") { _, _ ->
                performClearBuilds(keepLatest = true)
            }
            .show()
    }

    private fun confirmClearAll() {
        val totalCount = builds.size
        if (totalCount <= 0) return
        val totalBytes = builds.sumOf { it.sizeBytes.coerceAtLeast(0L) }
        val sizeStr = BuildsJsonParser.formatBytes(totalBytes)
        val noun = if (totalCount == 1) "build" else "builds"
        AlertDialog.Builder(this)
            .setTitle("Clear All Desktop Builds?")
            .setMessage("Delete all $totalCount marked $noun ($sizeStr) on desktop and clean cached phone APKs?")
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Clear All") { _, _ ->
                performClearBuilds(keepLatest = false)
            }
            .show()
    }

    private fun performClearBuilds(keepLatest: Boolean) {
        setMutatingState(true)
        status.text = if (keepLatest) "Clearing older builds…" else "Clearing all builds…"
        Thread {
            val res = client.clearBuilds(keepLatest = keepLatest)
            val localFreed = if (res.ok) client.clearLocalBuildCache() else 0L
            runOnUiThread {
                setMutatingState(false)
                if (!res.ok) {
                    val msg = res.error ?: "Cleanup failed"
                    status.text = msg
                    Toast.makeText(this, msg, Toast.LENGTH_SHORT).show()
                    return@runOnUiThread
                }
                applyBuildsList(res.builds)
                val toastMsg = BuildsJsonParser.formatSummaryToast(res, localFreed)
                Snackbar.make(rootView, toastMsg, Snackbar.LENGTH_SHORT).show()
            }
        }.start()
    }

    private fun installApk(b: BuildInfo) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && !packageManager.canRequestPackageInstalls()) {
            status.text = "Allow \"Install unknown apps\" for Magic, then tap the build again."
            try {
                startActivity(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                    Uri.parse("package:$packageName")))
            } catch (e: Exception) {
                Toast.makeText(this, "Enable it in Settings → Apps → Magic → Install unknown apps", Toast.LENGTH_LONG).show()
            }
            return
        }
        status.text = "Downloading ${b.singleFile}…"
        Thread {
            val file = client.downloadBuildToCache(b.name, b.singleFile)
            runOnUiThread {
                if (file == null) {
                    status.text = "Download failed."
                    return@runOnUiThread
                }
                status.text = "Opening installer…"
                try {
                    val uri = FileProvider.getUriForFile(this, "$packageName.fileprovider", file)
                    startActivity(Intent(Intent.ACTION_VIEW).apply {
                        setDataAndType(uri, "application/vnd.android.package-archive")
                        addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
                    })
                } catch (e: Exception) {
                    status.text = "Couldn't open the installer: ${e.message}"
                }
            }
        }.start()
    }

    private fun applyBuildsList(items: List<BuildInfo>) {
        builds = items
        updateActionButtons()
        if (items.isEmpty()) {
            list.visibility = View.GONE
            status.text = "Nothing built on the desktop yet."
            return
        }
        val totalBytes = items.sumOf { it.sizeBytes.coerceAtLeast(0L) }
        val noun = if (items.size == 1) "build" else "builds"
        status.text = "${items.size} $noun (${BuildsJsonParser.formatBytes(totalBytes)}) • Tap a row to install or download."
        list.visibility = View.VISIBLE
        list.adapter = object : ArrayAdapter<BuildInfo>(this@BuildsActivity, R.layout.item_build_row, items) {
            override fun getView(p: Int, cv: View?, parent: ViewGroup): View {
                val row = cv ?: LayoutInflater.from(context).inflate(R.layout.item_build_row, parent, false)
                val b = items[p]
                val titleView = row.findViewById<TextView>(R.id.build_row_title)
                val subView = row.findViewById<TextView>(R.id.build_row_subtitle)
                val delBtn = row.findViewById<ImageButton>(R.id.build_row_delete_btn)

                val verSuffix = if (b.version.isNotBlank()) " · v${b.version}" else ""
                titleView.text = if (b.isApk) "${b.name}  (install)$verSuffix" else "${b.name}$verSuffix"

                val sizeText = BuildsJsonParser.formatBytes(b.sizeBytes)
                val filesLabel = if (b.fileCount == 1) "1 file" else "${b.fileCount} files"
                val goalPrefix = if (b.goal.isNotBlank()) "${b.goal}  ·  " else ""
                subView.text = "$goalPrefix$sizeText, $filesLabel" + if (b.tooBig) "  (too big)" else ""

                delBtn.isEnabled = !mutating
                delBtn.alpha = if (!mutating) 1.0f else 0.45f
                delBtn.setOnClickListener {
                    if (!mutating) {
                        confirmDeleteSingle(b)
                    }
                }
                return row
            }
        }
    }

    private fun showNewHiveBuildDialog() {
        val container = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            val pad = (resources.displayMetrics.density * 16).toInt()
            setPadding(pad, pad / 2, pad, 0)
        }
        val nameInput = EditText(this).apply {
            hint = "Folder name (optional, e.g. my-tool)"
            setSingleLine(true)
        }
        val goalInput = EditText(this).apply {
            hint = "What should Hive build and verify?"
            minLines = 3
        }
        container.addView(nameInput)
        container.addView(goalInput)

        AlertDialog.Builder(this)
            .setTitle("New Hive Build")
            .setMessage("Runs directly through the 5-stage adversarial verification harness in an isolated worktree.")
            .setView(container)
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Start Build") { _, _ ->
                val name = nameInput.text.toString().trim()
                val goal = goalInput.text.toString().trim()
                if (goal.isEmpty()) {
                    Toast.makeText(this, "Enter a build goal first.", Toast.LENGTH_SHORT).show()
                    return@setPositiveButton
                }
                val resultIntent = Intent().apply {
                    putExtra(EXTRA_HIVE_BUILD_NAME, name)
                    putExtra(EXTRA_HIVE_BUILD_GOAL, goal)
                }
                setResult(RESULT_OK, resultIntent)
                finish()
            }
            .show()
    }

    private fun refresh() {
        status.text = "Loading…"
        list.visibility = View.GONE
        actionsRow.visibility = View.GONE
        Thread {
            val (items, err) = client.listBuilds()
            runOnUiThread {
                if (err != null) {
                    builds = emptyList()
                    updateActionButtons()
                    status.text = err
                } else {
                    applyBuildsList(items)
                }
            }
        }.start()
    }
}
