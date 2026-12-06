package com.gremlin.app.local

import android.Manifest
import android.app.AlertDialog
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Bundle
import android.text.InputType
import android.text.TextUtils
import android.util.Base64
import android.view.Gravity
import android.view.View
import android.view.WindowManager
import android.view.ViewGroup
import android.widget.Button
import android.widget.ImageView
import android.widget.EditText
import android.widget.HorizontalScrollView
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.lifecycle.lifecycleScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import com.gremlin.app.R
import com.gremlin.app.attach.Attachments
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL

/**
 * REA MODE Cockpit (local build only; never committed).
 *
 * Dedicated reverse-engineering workspace matching Private Mode's self-contained layout:
 *  - Live REA MCP status header + Active Target selector pill (switch/delete uploaded targets)
 *  - 4-way Capture & Upload Dock:
 *      1. Upload APK / Binary / File (preserves real display name via OpenableColumns)
 *      2. Pick Installed Phone App (extracts any installed app's APK directly from the phone)
 *      3. Android Camera (with runtime CAMERA permission gate + REA Vision analysis)
 *      4. Pick Screenshot / Photo from gallery for REA Vision OCR & UI/code inspection
 *  - Categorized 1-Tap REA Command Deck (Android/APK, Native/ELF/PE, Web/JS/Data, AI & Recon,
 *    plus a searchable picker for all 255 REA MCP tools)
 *  - Persistent transcript (saved to rea_history.json, long-press any card to copy)
 */
class ReaActivity : AppCompatActivity() {

    private data class CommandChip(
        val label: String,
        val command: String,
        val promptHint: String? = null,
        val promptTitle: String? = null
    )

    private lateinit var transcript: LinearLayout
    private lateinit var scroll: ScrollView
    private lateinit var input: EditText
    private lateinit var sendBtn: Button
    private lateinit var statusLine: TextView
    private lateinit var busySpinner: ProgressBar
    private lateinit var mcpBadge: TextView
    private lateinit var targetPill: TextView
    private lateinit var chipRow: LinearLayout
    private lateinit var categoryRow: LinearLayout

    private val conn by lazy { getSharedPreferences("magic_prefs", Context.MODE_PRIVATE) }
    private val historyFile by lazy { File(filesDir, "rea_history.json") }

    private var activeTargetName: String = ""
    private var activeTargetKind: String = ""
    private var cachedTargets: JSONArray = JSONArray()
    private var selectedCategory: String = "APK / Android"
    @Volatile private var busy: Boolean = false

    private val commandCategories: LinkedHashMap<String, List<CommandChip>> = linkedMapOf(
        "APK / Android" to listOf(
            CommandChip("APK Summary", "summary"),
            CommandChip("Signature & Certs", "signature"),
            CommandChip("Permissions & Manifest", "permissions"),
            CommandChip("Decompile Main", "decompile"),
            CommandChip("Decompile Class…", "decompile", "com.example.MainActivity", "Class name to decompile via JADX:"),
            CommandChip("Search Classes…", "classes", "Main", "Search class names in APK (leave blank for all):"),
            CommandChip("Decompile Method…", "method", "com.example.MainActivity onCreate", "Enter <ClassName> <methodName>:"),
            CommandChip("Strings & URLs", "strings"),
            CommandChip("Decode Resources", "resources"),
            CommandChip("JNI / Native .so", "jni")
        ),
        "Native / Binary" to listOf(
            CommandChip("Binary Hardening", "hardening"),
            CommandChip("Sections Layout", "layout"),
            CommandChip("Byte Entropy", "entropy"),
            CommandChip("Native Exports", "exports"),
            CommandChip("ELF Notes", "elf"),
            CommandChip("Initializers", "initializers"),
            CommandChip("Objdump Disasm", "objdump"),
            CommandChip("PE Imports", "pe"),
            CommandChip("Go / Rust Info", "go_rust"),
            CommandChip("Strings & Calls", "strings")
        ),
        "Web / JS / Data" to listOf(
            CommandChip("Web Search…", "search", "CVE-2024-3094", "Search the internet:"),
            CommandChip("Fetch Web Page…", "fetch", "https://example.com", "Fetch readable text from URL:"),
            CommandChip("Analyze JS / URL", "js"),
            CommandChip("Inspect URL…", "", "https://example.com", "Enter URL to inspect with REA:"),
            CommandChip("Recover JS Source", "recover_javascript_sources"),
            CommandChip("WASM Interface", "wasm"),
            CommandChip("SQLite Schema", "sqlite"),
            CommandChip("GGUF Model Info", "model"),
            CommandChip("Python .pyc", "pyc"),
            CommandChip("PCAP Capture", "pcap"),
            CommandChip("Firmware Regions", "firmware")
        ),
        "Hardware" to listOf(
            CommandChip("Identify & Spec", "hw_identify"),
            CommandChip("Pull Case / Teardown", "hw_teardown"),
            CommandChip("Parts & Chips", "hw_parts"),
            CommandChip("System Map", "hw_system_map"),
            CommandChip("Label Parts", "hw_label_parts"),
            CommandChip("FCC ID Lookup", "hw_fcc")
        ),
        "AI & Recon" to listOf(
            CommandChip("Web Search…", "search", "CVE-2024-3094", "Search the internet:"),
            CommandChip("AI Explain Target", "Explain what this target does, its architecture, entry points, and notable findings based on the REA report."),
            CommandChip("AI Security Audit", "Audit this target for security risks, exported components, hardcoded URLs/secrets, risky permissions, or weak hardening."),
            CommandChip("AI Explain Main Code", "Decompile the main activity or entry point and explain its logic step by step."),
            CommandChip("/do Deep Recon", "/do Inspect the active REA target in detail and summarize key findings"),
            CommandChip("All 255 REA Tools…", "__PICK_TOOL__"),
            CommandChip("Help / Commands", "help")
        )
    )

    private val filePicker = registerForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        if (uri != null) uploadUri(uri)
    }

    private val photoPicker = registerForActivityResult(ActivityResultContracts.GetContent()) { uri ->
        if (uri != null) sendGalleryImage(uri)
    }

    // Full-resolution capture: the camera app writes the real photo into a
    // FileProvider cache file. (TakePicturePreview only ever returned the
    // camera's tiny in-memory thumbnail -- the ~12 KB, OCR-0-chars images.)
    private var pendingCameraFile: File? = null

    private companion object {
        const val STATE_PENDING_CAMERA = "rea_pending_camera_file"
        const val CRASH_FILE = "last_rea_crash.txt"
        @Volatile var crashCatcherInstalled = false
    }

    private val cameraCapture = registerForActivityResult(ActivityResultContracts.TakePicture()) { saved ->
        try {
            val f = pendingCameraFile
            pendingCameraFile = null
            when {
                saved && f != null && f.length() > 0L -> sendPhotoFile(f)
                saved -> bubble("⚠ Camera said it saved a photo, but the file is missing or empty " +
                                "(${f?.name ?: "no pending file -- REA Mode was restarted while the camera was open"}). Try again.", mine = false)
                else -> f?.delete()   // cancelled
            }
        } catch (t: Throwable) {
            reportImageError("Camera result", t)
        }
    }

    private val cameraPermLauncher = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        if (granted) {
            launchCameraSafe()
        } else {
            Toast.makeText(this, "Camera permission is required to snap photos in REA Mode", Toast.LENGTH_LONG).show()
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        // rotating (or the system killing us) while the camera app is open
        // must not lose the file it is writing into
        pendingCameraFile?.let { outState.putString(STATE_PENDING_CAMERA, it.absolutePath) }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        savedInstanceState?.getString(STATE_PENDING_CAMERA)?.let { pendingCameraFile = File(it) }
        installCrashCatcher()
        try { ReaImageCodec.pruneStale(this) } catch (_: Exception) {}
        title = "REA Mode"
        val d = resources.displayMetrics.density
        val pad = (12 * d).toInt()

        // --- 1. Top Cockpit Header Bar ---
        mcpBadge = TextView(this).apply {
            textSize = 12f
            typeface = Typeface.DEFAULT_BOLD
            setTextColor(Color.parseColor("#4ADE80"))
            text = "● REA Cockpit · Connecting…"
        }

        val clearBtn = TextView(this).apply {
            text = "Clear"
            textSize = 12f
            setTextColor(getColor(R.color.magic_text_secondary))
            setPadding((10 * d).toInt(), (4 * d).toInt(), (10 * d).toInt(), (4 * d).toInt())
            background = pillDrawable("#1E293B", "#334155")
            setOnClickListener { clearReaScreenAndServer() }
        }

        val headerTop = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            addView(mcpBadge, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
            addView(clearBtn)
        }

        targetPill = TextView(this).apply {
            textSize = 12.5f
            typeface = Typeface.MONOSPACE
            setTextColor(getColor(R.color.magic_text_primary))
            setPadding((12 * d).toInt(), (8 * d).toInt(), (12 * d).toInt(), (8 * d).toInt())
            background = pillDrawable("#0F172A", "#38BDF8")
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.MIDDLE
            text = "Target: (none loaded — tap Upload, Phone Apps, or here)"
            setOnClickListener { showTargetManagerDialog() }
        }

        // --- 2. 4-Button Capture & Upload Dock ---
        val uploadBtn = actionDockButton("Upload File/APK", "#1E293B", "#38BDF8") {
            filePicker.launch(arrayOf("*/*"))
        }
        val appsBtn = actionDockButton("Phone Apps", "#1E293B", "#A855F7") {
            showInstalledAppsPicker()
        }
        val cameraBtn = actionDockButton("Camera", "#1E293B", "#22C55E") {
            requestAndLaunchCamera()
        }
        val screenBtn = actionDockButton("Screenshot", "#1E293B", "#F59E0B") {
            photoPicker.launch("image/*")
        }

        val dockRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            val gap = (4 * d).toInt()
            listOf(uploadBtn, appsBtn, cameraBtn, screenBtn).forEachIndexed { idx, btn ->
                val lp = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
                if (idx > 0) lp.marginStart = gap
                addView(btn, lp)
            }
        }

        // --- 3. Categorized REA Command Deck ---
        categoryRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        val categoryScroll = HorizontalScrollView(this).apply {
            isHorizontalScrollBarEnabled = false
            addView(categoryRow)
        }

        chipRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        val chipScroll = HorizontalScrollView(this).apply {
            isHorizontalScrollBarEnabled = false
            addView(chipRow)
        }

        busySpinner = ProgressBar(this, null, android.R.attr.progressBarStyleSmall).apply {
            isIndeterminate = true
            visibility = View.GONE
        }

        statusLine = TextView(this).apply {
            textSize = 11.5f
            setTextColor(getColor(R.color.magic_text_secondary))
            setPadding(0, (4 * d).toInt(), 0, (4 * d).toInt())
            text = "Tap any REA command chip above, upload an app/binary, snap a photo, or ask Magic."
        }

        val statusRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            val spLp = LinearLayout.LayoutParams((16 * d).toInt(), (16 * d).toInt())
            spLp.marginEnd = (6 * d).toInt()
            addView(busySpinner, spLp)
            addView(statusLine, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        }

        // --- 4. Scrollable Monospace/Chat Transcript ---
        transcript = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(0, (4 * d).toInt(), 0, (8 * d).toInt())
        }
        scroll = ScrollView(this).apply {
            addView(transcript)
        }

        // --- 5. Bottom Prompt & Command Input Bar ---
        input = EditText(this).apply {
            hint = "Ask about target, search the internet, type REA command, or paste URL…"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_MULTI_LINE
            maxLines = 4
            textSize = 14f
            setTextColor(getColor(R.color.magic_text_primary))
            setHintTextColor(getColor(R.color.magic_text_secondary))
            setBackgroundResource(R.drawable.bg_input)
            setPadding((14 * d).toInt(), (10 * d).toInt(), (14 * d).toInt(), (10 * d).toInt())
        }

        sendBtn = Button(this).apply {
            text = "Run"
            isAllCaps = false
            setBackgroundResource(R.drawable.bg_btn_primary)
            setTextColor(getColor(R.color.magic_bg))
            setOnClickListener { onSendTyped() }
        }

        val bottomBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.BOTTOM
            addView(input, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
            val sLp = LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, (44 * d).toInt())
            sLp.marginStart = (8 * d).toInt()
            addView(sendBtn, sLp)
        }

        val rootLayout = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(getColor(R.color.magic_bg))
            setPadding(pad, pad, pad, pad)

            addView(headerTop)
            val tLp = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
            tLp.topMargin = (6 * d).toInt()
            addView(targetPill, tLp)

            val dLp = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
            dLp.topMargin = (8 * d).toInt()
            addView(dockRow, dLp)

            val catLp = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
            catLp.topMargin = (8 * d).toInt()
            addView(categoryScroll, catLp)

            val chLp = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
            chLp.topMargin = (4 * d).toInt()
            addView(chipScroll, chLp)

            addView(statusRow)
            addView(scroll, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f))
            addView(bottomBar)
        }

        setContentView(rootLayout)

        ViewCompat.setOnApplyWindowInsetsListener(rootLayout) { v, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime())
            v.setPadding(pad, bars.top + (6 * d).toInt(), pad, bars.bottom + (6 * d).toInt())
            insets
        }

        renderCategoryTabs()
        renderCommandChips()
        loadSavedHistory()
        showLastCrashIfAny()
        refreshStatus()
    }

    /**
     * No-ADB crash report: an uncaught exception anywhere in the app process
     * writes its stack trace to cacheDir/last_rea_crash.txt, then chains to the
     * previous (system) handler, so the app still dies normally. The next time
     * REA Mode opens it prints that trace in the output box and deletes it.
     */
    private fun installCrashCatcher() {
        if (crashCatcherInstalled) return
        crashCatcherInstalled = true
        val crashFile = File(cacheDir, CRASH_FILE)
        val previous = Thread.getDefaultUncaughtExceptionHandler()
        Thread.setDefaultUncaughtExceptionHandler { thread, error ->
            try {
                val sw = java.io.StringWriter()
                error.printStackTrace(java.io.PrintWriter(sw))
                crashFile.writeText(
                    "${java.util.Date()} · thread ${thread.name} · v${packageVersion()}\n$sw"
                )
            } catch (_: Throwable) {
            }
            previous?.uncaughtException(thread, error)
        }
    }

    private fun packageVersion(): String = try {
        packageManager.getPackageInfo(packageName, 0).versionName ?: "?"
    } catch (_: Exception) {
        "?"
    }

    private fun showLastCrashIfAny() {
        try {
            val f = File(cacheDir, CRASH_FILE)
            if (!f.isFile) return
            val trace = f.readText()
            f.delete()
            if (trace.isNotBlank()) {
                bubble("⚠ Magic crashed last time -- here is the stack trace (also safe to copy):\n\n" +
                       trace.take(6000), mine = false)
            }
        } catch (_: Exception) {
        }
    }

    /** Print an image-handling failure into the REA output box (class + message). */
    private fun reportImageError(where: String, t: Throwable) {
        val root = generateSequence(t) { it.cause }.last()
        val msg = buildString {
            append("⚠ $where failed: ${t.javaClass.simpleName}: ${t.message ?: "(no message)"}")
            if (root !== t) append("\n  caused by ${root.javaClass.simpleName}: ${root.message ?: ""}")
        }
        runOnUiThread {
            if (isFinishing || isDestroyed) return@runOnUiThread
            try { setBusyState(false, "") } catch (_: Throwable) {}
            bubble(msg, mine = false)
        }
    }

    private fun pillDrawable(fillHex: String, strokeHex: String, cornerDp: Float = 10f): GradientDrawable {
        val d = resources.displayMetrics.density
        return GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = cornerDp * d
            setColor(Color.parseColor(fillHex))
            setStroke((1 * d).toInt().coerceAtLeast(1), Color.parseColor(strokeHex))
        }
    }

    private fun actionDockButton(label: String, fillHex: String, strokeHex: String, onClick: () -> Unit): TextView {
        val d = resources.displayMetrics.density
        return TextView(this).apply {
            text = label
            textSize = 11.5f
            typeface = Typeface.DEFAULT_BOLD
            gravity = Gravity.CENTER
            setTextColor(getColor(R.color.magic_text_primary))
            setPadding((6 * d).toInt(), (9 * d).toInt(), (6 * d).toInt(), (9 * d).toInt())
            background = pillDrawable(fillHex, strokeHex, 8f)
            setOnClickListener { onClick() }
        }
    }

    private fun renderCategoryTabs() {
        val d = resources.displayMetrics.density
        categoryRow.removeAllViews()
        commandCategories.keys.forEachIndexed { idx, cat ->
            val active = (cat == selectedCategory)
            val tab = TextView(this).apply {
                text = cat
                textSize = 11.5f
                typeface = if (active) Typeface.DEFAULT_BOLD else Typeface.DEFAULT
                setTextColor(if (active) Color.parseColor("#0F172A") else getColor(R.color.magic_text_primary))
                setPadding((11 * d).toInt(), (5 * d).toInt(), (11 * d).toInt(), (5 * d).toInt())
                background = pillDrawable(
                    if (active) "#38BDF8" else "#1E293B",
                    if (active) "#38BDF8" else "#334155",
                    14f
                )
                setOnClickListener {
                    selectedCategory = cat
                    renderCategoryTabs()
                    renderCommandChips()
                }
            }
            val lp = LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT)
            if (idx > 0) lp.marginStart = (6 * d).toInt()
            categoryRow.addView(tab, lp)
        }
    }

    private fun renderCommandChips() {
        val d = resources.displayMetrics.density
        chipRow.removeAllViews()
        val chips = commandCategories[selectedCategory].orEmpty()
        chips.forEachIndexed { idx, chip ->
            val btn = TextView(this).apply {
                text = chip.label
                textSize = 11.5f
                setTextColor(Color.parseColor("#E2E8F0"))
                setPadding((10 * d).toInt(), (6 * d).toInt(), (10 * d).toInt(), (6 * d).toInt())
                background = pillDrawable("#0F172A", "#475569", 8f)
                setOnClickListener { onCommandChipTapped(chip) }
            }
            val lp = LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT)
            if (idx > 0) lp.marginStart = (6 * d).toInt()
            chipRow.addView(btn, lp)
        }
    }

    private fun onCommandChipTapped(chip: CommandChip) {
        if (chip.command == "__PICK_TOOL__") {
            showAllReaToolsPicker()
            return
        }
        if (chip.promptTitle != null) {
            val et = EditText(this).apply {
                hint = chip.promptHint ?: ""
                setText(chip.promptHint ?: "")
                setSelection(text.length)
            }
            AlertDialog.Builder(this)
                .setTitle(chip.promptTitle)
                .setView(et)
                .setPositiveButton("Run") { _, _ ->
                    val arg = et.text.toString().trim()
                    val full = listOf(chip.command, arg).filter { it.isNotEmpty() }.joinToString(" ")
                    if (full.isNotEmpty()) executeReaCommand(full, displayLabel = "${chip.label}: $arg")
                }
                .setNegativeButton("Cancel", null)
                .show()
            return
        }
        executeReaCommand(chip.command, displayLabel = chip.label)
    }

    private fun requestAndLaunchCamera() {
        try {
            val perm = ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA)
            if (perm == PackageManager.PERMISSION_GRANTED) {
                launchCameraSafe()
            } else {
                cameraPermLauncher.launch(Manifest.permission.CAMERA)
            }
        } catch (t: Throwable) {
            reportImageError("Camera permission", t)
        }
    }

    private fun launchCameraSafe() {
        try {
            val f = ReaImageCodec.newCameraFile(this)
            val uri = FileProvider.getUriForFile(this, "$packageName.fileprovider", f)
            pendingCameraFile = f
            cameraCapture.launch(uri)
        } catch (t: Throwable) {
            pendingCameraFile?.delete()
            pendingCameraFile = null
            reportImageError("Opening the camera", t)
        }
    }

    private fun sendPhotoFile(photo: File) {
        val customQuestion = input.text.toString().trim()
        input.setText("")
        val label = if (customQuestion.isEmpty()) "📷 Camera photo → REA Vision" else "📷 Camera photo: $customQuestion"
        bubble(label, mine = true)
        setBusyState(true, "REA Vision analyzing photo…")
        sendImage("Camera photo", Uri.fromFile(photo), customQuestion, cleanup = photo)
    }

    private fun sendGalleryImage(uri: Uri) {
        try {
            val customQuestion = input.text.toString().trim()
            input.setText("")
            val name = Attachments.displayName(this, uri)
            val label = if (customQuestion.isEmpty()) "🖼 Screenshot ($name) → REA Vision" else "🖼 $name: $customQuestion"
            bubble(label, mine = true)
            setBusyState(true, "REA Vision reading $name…")
            sendImage("Image $name", uri, customQuestion, cleanup = null)
        } catch (t: Throwable) {
            reportImageError("Screenshot / gallery image", t)
        }
    }

    /** Prep (upright, <=1600 px, JPEG 88) + upload on Dispatchers.IO; every failure is shown. */
    // Screen stays on while any upload / scan is in flight: a scan can take
    // minutes on the desktop, and a phone that sleeps mid-request drops the
    // socket ("SocketException: Software caused connection abort").
    private var inFlight = 0

    private fun keepAwake(on: Boolean) {
        runOnUiThread {
            if (on) {
                if (inFlight++ == 0) window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            } else if (inFlight > 0 && --inFlight == 0) {
                window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            }
        }
    }

    /** A clean status line for a dropped / timed-out scan request, or null. */
    private fun networkScanHint(r: JSONObject?): String? {
        val err = r?.optString("error").orEmpty()
        if (err.isEmpty()) return null
        val net = listOf("SocketException", "SocketTimeout", "timeout", "connection abort", "Connection reset", "ConnectException")
        if (net.none { err.contains(it, ignoreCase = true) }) return null
        return "⚠ The connection dropped while the desktop was still working ($err).\n" +
            "If the photo reached the desktop it is already saved as the active REA target -- " +
            "say `rescan` to run vision again, or just ask your question."
    }

    private fun sendImage(what: String, uri: Uri, question: String, cleanup: File?) {
        lifecycleScope.launch {
            keepAwake(true)
            try {
                val (kb, r) = withContext(Dispatchers.IO) {
                    try {
                        val jpeg = ReaImageCodec.prepareJpeg(this@ReaActivity, uri)
                        val b64 = Base64.encodeToString(jpeg, Base64.NO_WRAP)
                        (jpeg.size / 1024) to call(
                            "/rea", "POST",
                            JSONObject().put("image", b64).put("image_mime", "image/jpeg").put("message", question)
                        )
                    } finally {
                        cleanup?.delete()   // upload done or failed: don't let the cache grow
                    }
                }
                if (isFinishing || isDestroyed) return@launch
                setBusyState(false, "Vision inspection complete ($kb KB sent).")
                applyStatusFromJson(r)
                bubble(networkScanHint(r) ?: answerOf(r), mine = false)
                showImageIfAny(r)
            } catch (c: kotlinx.coroutines.CancellationException) {
                throw c   // screen closed mid-upload: not an image error
            } catch (t: Throwable) {
                reportImageError(what, t)
            } finally {
                keepAwake(false)
            }
        }
    }

    private fun uploadUri(uri: Uri) {
        val name = Attachments.displayName(this, uri)
        bubble("⬆ Uploading $name to REA workspace…", mine = true)
        setBusyState(true, "Uploading & reverse-engineering $name…")
        Thread {
            val bytes = try { contentResolver.openInputStream(uri)?.use { it.readBytes() } } catch (_: Exception) { null }
            if (bytes == null) {
                runOnUiThread {
                    if (isFinishing || isDestroyed) return@runOnUiThread
                    setBusyState(false, "Upload failed.")
                    bubble("Couldn't read file $name from phone storage.", mine = false)
                }
                return@Thread
            }
            uploadRawBytes(name, bytes)
        }.start()
    }

    private fun uploadRawBytes(filename: String, bytes: ByteArray) {
        keepAwake(true)
        val b64 = Base64.encodeToString(bytes, Base64.NO_WRAP)
        val r = try { call(
            "/rea", "POST",
            JSONObject()
                .put("filename", filename)
                .put("file_b64", b64)
                .put("message", "reverse engineer this")
        ) } finally {
            keepAwake(false)
        }
        runOnUiThread {
            if (isFinishing || isDestroyed) return@runOnUiThread
            setBusyState(false, "Target loaded.")
            applyStatusFromJson(r)
            bubble(networkScanHint(r) ?: answerOf(r), mine = false)
        }
    }

    private fun showInstalledAppsPicker() {
        setBusyState(true, "Scanning installed phone apps…")
        Thread {
            val pm = packageManager
            val apps = try {
                pm.getInstalledApplications(PackageManager.GET_META_DATA)
            } catch (_: Exception) {
                emptyList<ApplicationInfo>()
            }
            data class AppItem(val label: String, val pkg: String, val sourceDir: String, val isUser: Boolean, val sizeKb: Long)
            val items = apps.mapNotNull { info ->
                val src = info.sourceDir ?: return@mapNotNull null
                val f = File(src)
                if (!f.exists() || !f.canRead()) return@mapNotNull null
                val lbl = try { pm.getApplicationLabel(info).toString() } catch (_: Exception) { info.packageName }
                val isUser = (info.flags and ApplicationInfo.FLAG_SYSTEM) == 0
                AppItem(lbl, info.packageName, src, isUser, f.length() / 1024L)
            }.sortedWith(compareByDescending<AppItem> { it.isUser }.thenBy { it.label.lowercase() })

            runOnUiThread {
                if (isFinishing || isDestroyed) return@runOnUiThread
                setBusyState(false, "")
                if (items.isEmpty()) {
                    Toast.makeText(this, "No readable installed APKs found", Toast.LENGTH_SHORT).show()
                    return@runOnUiThread
                }
                val labels = items.map { item ->
                    val tag = if (item.isUser) "USER" else "SYS"
                    "[$tag] ${item.label}\n${item.pkg} (${item.sizeKb} KB)"
                }.toTypedArray()

                AlertDialog.Builder(this)
                    .setTitle("Pick Installed App to Reverse-Engineer (${items.size})")
                    .setItems(labels) { _, which ->
                        val picked = items[which]
                        val outName = "${picked.pkg}.apk"
                        bubble("📱 Extracting installed APK: ${picked.label} ($outName)…", mine = true)
                        setBusyState(true, "Uploading $outName (${picked.sizeKb} KB) to REA…")
                        Thread {
                            val bytes = try { File(picked.sourceDir).readBytes() } catch (_: Exception) { null }
                            if (bytes == null) {
                                runOnUiThread {
                                    if (isFinishing || isDestroyed) return@runOnUiThread
                                    setBusyState(false, "")
                                    bubble("Couldn't read ${picked.sourceDir}.", mine = false)
                                }
                            } else {
                                uploadRawBytes(outName, bytes)
                            }
                        }.start()
                    }
                    .setNegativeButton("Cancel", null)
                    .show()
            }
        }.start()
    }

    private fun showTargetManagerDialog() {
        val len = cachedTargets.length()
        val options = mutableListOf<String>()
        val paths = mutableListOf<String>()
        for (i in 0 until len) {
            val obj = cachedTargets.optJSONObject(i) ?: continue
            val nm = obj.optString("name", "")
            val kind = obj.optString("kind", "file").uppercase()
            val kb = obj.optLong("size_bytes", 0L) / 1024L
            val mark = if (nm == activeTargetName) "★ " else "   "
            options.add("$mark$nm  [$kind · $kb KB]")
            paths.add(nm)
        }
        options.add("➕ Upload new APK / file from phone…")
        options.add("📱 Pick from installed phone apps…")
        options.add("🌐 Enter custom URL or desktop file path…")
        if (activeTargetName.isNotEmpty()) {
            options.add("🗑 Delete active target ($activeTargetName)")
        }

        AlertDialog.Builder(this)
            .setTitle("REA Active Target")
            .setItems(options.toTypedArray()) { _, which ->
                when {
                    which < paths.size -> {
                        val chosen = paths[which]
                        setBusyState(true, "Switching target to $chosen…")
                        Thread {
                            val r = call("/rea", "POST", JSONObject().put("action", "select_target").put("target", chosen))
                            runOnUiThread {
                                if (isFinishing || isDestroyed) return@runOnUiThread
                                setBusyState(false, "")
                                applyStatusFromJson(r)
                                bubble(answerOf(r), mine = false)
                            }
                        }.start()
                    }
                    options[which].startsWith("➕") -> filePicker.launch(arrayOf("*/*"))
                    options[which].startsWith("📱") -> showInstalledAppsPicker()
                    options[which].startsWith("🌐") -> {
                        val et = EditText(this).apply { hint = "https://... or /path/on/desktop" }
                        AlertDialog.Builder(this)
                            .setTitle("Inspect URL or Desktop Path")
                            .setView(et)
                            .setPositiveButton("Inspect") { _, _ ->
                                val t = et.text.toString().trim()
                                if (t.isNotEmpty()) executeReaCommand(t)
                            }
                            .setNegativeButton("Cancel", null)
                            .show()
                    }
                    options[which].startsWith("🗑") -> {
                        val toDel = activeTargetName
                        setBusyState(true, "Deleting $toDel…")
                        Thread {
                            val r = call("/rea", "POST", JSONObject().put("action", "delete_target").put("target", toDel))
                            runOnUiThread {
                                if (isFinishing || isDestroyed) return@runOnUiThread
                                setBusyState(false, "")
                                applyStatusFromJson(r)
                                bubble(answerOf(r), mine = false)
                            }
                        }.start()
                    }
                }
            }
            .setNegativeButton("Close", null)
            .show()
    }

    private fun showAllReaToolsPicker() {
        setBusyState(true, "Loading REA MCP tool catalog…")
        Thread {
            val r = call("/rea", "POST", JSONObject().put("action", "list_tools"))
            val arr = r?.optJSONArray("tools") ?: JSONArray()
            val names = mutableListOf<String>()
            val labels = mutableListOf<String>()
            for (i in 0 until arr.length()) {
                val o = arr.optJSONObject(i) ?: continue
                val nm = o.optString("name", "")
                val desc = o.optString("description", "")
                if (nm.isNotEmpty()) {
                    names.add(nm)
                    labels.add(if (desc.isNotEmpty()) "$nm\n$desc" else nm)
                }
            }
            runOnUiThread {
                if (isFinishing || isDestroyed) return@runOnUiThread
                setBusyState(false, "")
                if (names.isEmpty()) {
                    Toast.makeText(this, "Couldn't load REA tool catalog", Toast.LENGTH_SHORT).show()
                    return@runOnUiThread
                }
                AlertDialog.Builder(this)
                    .setTitle("All REA MCP Tools (${names.size})")
                    .setItems(labels.toTypedArray()) { _, which ->
                        val pickedTool = names[which]
                        executeReaCommand(pickedTool, displayLabel = "Tool: $pickedTool")
                    }
                    .setNegativeButton("Close", null)
                    .show()
            }
        }.start()
    }

    private val reaClearRegex = Regex(
        """^(?:/?(?:chat\s+)?)?(?:clear|clear\s+(?:the\s+|this\s+|our\s+|all\s+)?(?:chat|conversation|history|screen|messages?)|start\s+(?:fresh|over)|wipe\s+(?:the\s+|this\s+|our\s+)?(?:chat|conversation|history|screen|messages?)|reset\s+(?:the\s+|this\s+)?(?:chat|conversation|screen))[.!?\s]*$""",
        RegexOption.IGNORE_CASE
    )

    private fun clearReaScreenAndServer() {
        transcript.removeAllViews()
        try { historyFile.delete() } catch (_: Exception) {}
        statusLine.text = "Cleared — fresh start."
        Thread {
            try { call("/rea", "POST", JSONObject().put("action", "clear")) } catch (_: Exception) {}
        }.start()
    }

    private fun onSendTyped() {
        val text = input.text.toString().trim()
        if (text.isEmpty()) return
        input.setText("")
        if (reaClearRegex.matches(text)) {
            clearReaScreenAndServer()
            return
        }
        executeReaCommand(text)
    }

    private fun executeReaCommand(command: String, displayLabel: String? = null) {
        if (reaClearRegex.matches(command.trim())) {
            clearReaScreenAndServer()
            return
        }
        if (busy) {
            Toast.makeText(this, "REA is busy — wait for the current operation to finish", Toast.LENGTH_SHORT).show()
            return
        }
        val shown = displayLabel ?: command
        bubble("» $shown", mine = true)
        setBusyState(true, "REA running: $shown…")
        Thread {
            val body = JSONObject().put("message", command)
            if (activeTargetName.isNotEmpty()) {
                body.put("target", activeTargetName)
            }
            val r = call("/rea", "POST", body)
            runOnUiThread {
                if (isFinishing || isDestroyed) return@runOnUiThread
                setBusyState(false, "Ready.")
                applyStatusFromJson(r)
                bubble(answerOf(r), mine = false)
                showImageIfAny(r)
            }
        }.start()
    }

    /** An annotated scan in the reply (`image_b64`, e.g. "label the parts") ->
     *  inline image card; tap it for a full-screen pinch-zoom viewer. */
    private fun showImageIfAny(r: JSONObject?) {
        if (r == null) return
        r.optString("image_b64").takeIf { it.isNotEmpty() }?.let { showInlineImage(it, "Annotated scan -- tap to zoom") }
        val arr = r.optJSONArray("images") ?: return
        for (i in 0 until arr.length()) {
            val o = arr.optJSONObject(i) ?: continue
            val b = o.optString("b64")
            if (b.isNotEmpty()) showInlineImage(b, o.optString("caption", "Teardown photo"))
        }
    }

    private fun showInlineImage(b64: String, caption: String) {
        val bmp = try {
            val bytes = Base64.decode(b64, Base64.DEFAULT)
            android.graphics.BitmapFactory.decodeByteArray(bytes, 0, bytes.size)
        } catch (t: Throwable) {
            bubble("⚠ Couldn't show the annotated image: ${t.javaClass.simpleName}: ${t.message}", mine = false)
            null
        } ?: return
        val d = resources.displayMetrics.density
        val iv = ImageView(this).apply {
            setImageBitmap(bmp)
            adjustViewBounds = true
            scaleType = ImageView.ScaleType.FIT_CENTER
            contentDescription = caption
            background = pillDrawable("#0B1120", "#1E3A8A", 10f)
            setPadding((4 * d).toInt(), (4 * d).toInt(), (4 * d).toInt(), (4 * d).toInt())
            setOnClickListener { showFullScreen(bmp) }
        }
        val lp = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
        lp.topMargin = (6 * d).toInt()
        transcript.addView(iv, lp)
        if (caption.isNotEmpty()) {
            transcript.addView(TextView(this).apply {
                text = "▲ $caption · tap to zoom"
                textSize = 10.5f
                setTextColor(Color.parseColor("#94A3B8"))
                setPadding((6 * d).toInt(), (2 * d).toInt(), 0, 0)
            })
        }
        scroll.post { scroll.fullScroll(ScrollView.FOCUS_DOWN) }
    }

    private fun showFullScreen(bmp: android.graphics.Bitmap) {
        val dlg = android.app.Dialog(this, android.R.style.Theme_Black_NoTitleBar_Fullscreen)
        val zoom = ReaZoomImageView(this).apply { setImageBitmap(bmp) }
        val frame = android.widget.FrameLayout(this).apply {
            setBackgroundColor(Color.BLACK)
            addView(zoom, android.widget.FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
            val close = TextView(this@ReaActivity).apply {
                text = "✕"
                textSize = 26f
                setTextColor(Color.WHITE)
                setPadding(40, 40, 40, 40)
                setOnClickListener { dlg.dismiss() }
            }
            addView(close, android.widget.FrameLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.TOP or Gravity.END))
        }
        dlg.setContentView(frame)
        dlg.show()
    }

    private fun refreshStatus() {
        Thread {
            val r = call("/rea/status", "GET", null)
                ?: call("/rea", "POST", JSONObject().put("action", "status"))
            runOnUiThread {
                if (isFinishing || isDestroyed) return@runOnUiThread
                applyStatusFromJson(r)
                if (transcript.childCount == 0) {
                    val tName = activeTargetName.ifEmpty { "none yet — tap Upload File/APK or Phone Apps above" }
                    bubble(
                        "REA Mode Cockpit online.\n" +
                            "Active Target: $tName\n\n" +
                            "• Tap Upload File/APK or Phone Apps to load an app or binary\n" +
                            "• Tap Camera or Screenshot for REA Vision OCR & UI/code inspection\n" +
                            "• Tap Web Search… or type `search <query>` to search the internet\n" +
                            "• Tap any command chip above or ask Magic a reverse-engineering question below.",
                        mine = false,
                        persist = false
                    )
                }
            }
        }.start()
    }

    private fun applyStatusFromJson(r: JSONObject?) {
        if (r == null) {
            mcpBadge.text = "● REA Cockpit · Desktop unreachable"
            mcpBadge.setTextColor(Color.parseColor("#F87171"))
            return
        }
        val ready = r.optBoolean("mcp_ready", true)
        val count = r.optInt("tool_count", 255)
        mcpBadge.text = if (ready) "● REA MCP · $count tools ready" else "● REA Cockpit · Offline fallback"
        mcpBadge.setTextColor(if (ready) Color.parseColor("#4ADE80") else Color.parseColor("#FBBF24"))

        r.optJSONArray("targets")?.let { cachedTargets = it }
        val act = r.optJSONObject("active_target")
        if (act != null) {
            val prevName = activeTargetName
            activeTargetName = act.optString("name", "")
            activeTargetKind = act.optString("kind", "file").uppercase()
            if (activeTargetName != prevName) autoSelectCategory(activeTargetKind)
            val kb = act.optLong("size_bytes", 0L) / 1024L
            targetPill.text = "Target: $activeTargetName  [$activeTargetKind · $kb KB]  ▾"
        } else if (cachedTargets.length() == 0) {
            activeTargetName = ""
            activeTargetKind = ""
            targetPill.text = "Target: (none loaded — tap Upload, Phone Apps, or here)"
        }
    }

    /** Photo/image target -> Hardware tab; APK -> APK / Android (only when the target changes). */
    private fun autoSelectCategory(kind: String) {
        val want = when (kind.uppercase()) {
            "IMAGE" -> "Hardware"
            "APK" -> "APK / Android"
            else -> null
        } ?: return
        if (want != selectedCategory && commandCategories.containsKey(want)) {
            selectedCategory = want
            renderCategoryTabs()
            renderCommandChips()
        }
    }

    private fun setBusyState(isBusy: Boolean, msg: String) {
        busy = isBusy
        sendBtn.isEnabled = !isBusy
        busySpinner.visibility = if (isBusy) View.VISIBLE else View.GONE
        if (msg.isNotEmpty()) {
            statusLine.text = msg
        }
    }

    private fun bubble(text: String, mine: Boolean, persist: Boolean = true) {
        val d = resources.displayMetrics.density
        val tv = TextView(this).apply {
            this.text = text
            textSize = if (mine) 13.5f else 12.5f
            setTextColor(getColor(if (mine) R.color.magic_text_primary else R.color.magic_accent))
            setPadding((12 * d).toInt(), (10 * d).toInt(), (12 * d).toInt(), (10 * d).toInt())
            background = pillDrawable(
                if (mine) "#1E293B" else "#0B1120",
                if (mine) "#334155" else "#1E3A8A",
                10f
            )
            if (!mine) typeface = Typeface.MONOSPACE
            setOnLongClickListener {
                val cm = getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager
                cm?.setPrimaryClip(ClipData.newPlainText("REA Output", text))
                Toast.makeText(this@ReaActivity, "Copied to clipboard", Toast.LENGTH_SHORT).show()
                true
            }
        }
        val lp = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
        lp.topMargin = (6 * d).toInt()
        transcript.addView(tv, lp)
        scroll.post { scroll.fullScroll(ScrollView.FOCUS_DOWN) }
        if (persist) saveHistoryEntry(text, mine)
    }

    private fun saveHistoryEntry(text: String, mine: Boolean) {
        try {
            val arr = if (historyFile.exists()) JSONArray(historyFile.readText()) else JSONArray()
            arr.put(JSONObject().put("text", text).put("mine", mine))
            val trimmed = JSONArray()
            val start = (arr.length() - 60).coerceAtLeast(0)
            for (i in start until arr.length()) {
                trimmed.put(arr.getJSONObject(i))
            }
            historyFile.writeText(trimmed.toString())
        } catch (_: Exception) {}
    }

    private fun loadSavedHistory() {
        if (!historyFile.exists()) return
        try {
            val arr = JSONArray(historyFile.readText())
            for (i in 0 until arr.length()) {
                val o = arr.optJSONObject(i) ?: continue
                bubble(o.optString("text", ""), o.optBoolean("mine", false), persist = false)
            }
        } catch (_: Exception) {}
    }

    private fun confirmClearHistory() {
        AlertDialog.Builder(this)
            .setTitle("Clear REA transcript?")
            .setMessage("This clears the on-screen REA transcript (uploaded target files stay available).")
            .setPositiveButton("Clear") { _, _ ->
                transcript.removeAllViews()
                try { historyFile.delete() } catch (_: Exception) {}
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun baseUrl(): String {
        val explicit = conn.getString("server_url", "")?.trim().orEmpty().trimEnd('/')
        if (explicit.isNotEmpty()) return explicit
        val host = conn.getString("host", null)?.trim().orEmpty()
        val port = conn.getInt("port", 0)
        return if (host.isNotEmpty() && port > 0) "http://$host:$port" else ""
    }

    private fun authToken(): String =
        conn.getString("token", null)?.takeIf { it.isNotEmpty() }
            ?: conn.getString("chat_token", "")
            ?: ""

    private fun answerOf(r: JSONObject?): String {
        if (r == null) return "Couldn't reach Magic desktop — check that the phone is paired and Magic server is running."
        val ans = r.optString("answer", "").trim()
        if (ans.isNotEmpty()) return ans
        val err = r.optString("error", "").trim()
        if (err.isNotEmpty()) return "REA error: $err"
        return "No response from Magic."
    }

    private fun call(path: String, method: String, body: JSONObject?): JSONObject? {
        val base = baseUrl()
        val token = authToken()
        if (base.isEmpty()) {
            return JSONObject().put("error", "Phone is not paired with a desktop yet (open Settings to pair).")
        }
        return try {
            val c = (URL("$base$path").openConnection() as HttpURLConnection).apply {
                requestMethod = method
                if (token.isNotEmpty()) {
                    setRequestProperty("Authorization", "Bearer $token")
                }
                connectTimeout = 12_000
                readTimeout = 300_000
                if (body != null) {
                    doOutput = true
                    setRequestProperty("Content-Type", "application/json")
                    outputStream.use { it.write(body.toString().toByteArray(Charsets.UTF_8)) }
                }
            }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val raw = stream?.bufferedReader()?.use { it.readText() }.orEmpty()
            c.disconnect()
            if (raw.isNotEmpty()) {
                try {
                    JSONObject(raw)
                } catch (_: Exception) {
                    JSONObject().put("error", "HTTP $code: ${raw.take(200)}")
                }
            } else {
                JSONObject().put("error", "HTTP $code (empty body)")
            }
        } catch (e: Exception) {
            JSONObject().put("error", "${e.javaClass.simpleName}: ${e.message ?: "connection failed"}")
        }
    }
}
