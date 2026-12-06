package com.gremlin.app.local

import android.animation.ArgbEvaluator
import android.animation.ValueAnimator
import android.app.Activity
import android.app.AlertDialog
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.graphics.RenderEffect
import android.graphics.Shader
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.hardware.biometrics.BiometricPrompt
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.CancellationSignal
import android.os.Handler
import android.os.Looper
import android.speech.RecognizerIntent
import android.speech.tts.TextToSpeech
import android.text.Editable
import android.text.InputType
import android.text.TextWatcher
import android.view.GestureDetector
import android.view.Gravity
import android.view.HapticFeedbackConstants
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.HorizontalScrollView
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import android.widget.VideoView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import com.gremlin.app.R
import com.gremlin.app.ThinkingKeepAliveService
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.Locale
import java.util.zip.ZipInputStream
import kotlin.math.abs
import kotlin.math.sqrt

/**
 * Private mode orchestrator (local build only; never committed).
 * Modularized across PrivateCryptoVault, PrivateBubbleFormatter, PrivateApiClient,
 * PrivateGalleryOverlay, PrivateVaultManager, and PrivatePersonaEditor (#100).
 */
class PrivateChatActivity : AppCompatActivity(), SensorEventListener {

    private val modelTactics = PrivateTactics.list

    private val presets = linkedMapOf(
        "Flirty" to "relentlessly flirty and teasing \u2014 double meanings, sly compliments, lip-biting; every line is a come-on",
        "Romantic" to "deeply romantic and tender \u2014 slow-burn longing, whispered affection, eyes locked, aching for him",
        "Dominant" to "fully dominant and commanding \u2014 she runs the scene, gives the orders, takes what she wants, no hesitation",
        "Submissive" to "soft and submissive \u2014 eager to please, waits for his lead, blushing, breathless, yes-sir",
        "Playful" to "bubbly and playful \u2014 giggly, mischievous, teasing banter, dares and games, light and fun",
        "Dark & intense" to "dark, intense and dominant \u2014 low dangerous voice, possessive, raw and unfiltered, zero sweetness, an edge that never lets up",
        "Sweet & caring" to "sweet and caring \u2014 gentle, nurturing, cozy, reassuring, warm",
        "Custom" to ""
    )

    private lateinit var transcript: LinearLayout
    private lateinit var scroll: ScrollView
    private lateinit var input: EditText
    private lateinit var send: Button
    private lateinit var micBtn: TextView
    private lateinit var girlsBtn: Button
    private lateinit var saveBtn: Button
    private lateinit var savedBtn: Button
    private lateinit var status: TextView
    private lateinit var healthDot: TextView
    private lateinit var avatar: ImageView
    private lateinit var avatar2: ImageView
    private lateinit var avatar3: ImageView
    private lateinit var galleryFrame: FrameLayout
    private lateinit var bigImage: ImageView
    private lateinit var bigVideo: VideoView
    private lateinit var galleryCaption: TextView
    private lateinit var galleryBar: LinearLayout
    private lateinit var personaName: TextView
    private lateinit var moodBadge: TextView
    private lateinit var sceneBadge: TextView
    private lateinit var nudgeBadge: TextView
    private lateinit var collapseBtn: TextView
    private lateinit var chromePanel: LinearLayout
    private lateinit var ambientBackdrop: ImageView
    private lateinit var ambientScrim: View
    private lateinit var ambientVignette: View
    private lateinit var tensionTrack: FrameLayout
    private lateinit var tensionFill: View
    private lateinit var findBar: LinearLayout
    private lateinit var findInput: EditText
    private lateinit var thumbRow: LinearLayout
    private lateinit var thumbScroll: HorizontalScrollView
    private lateinit var chipsRow: LinearLayout
    private lateinit var chipsScroll: HorizontalScrollView
    private lateinit var emptyStarterBar: LinearLayout
    private lateinit var startModeBtn: TextView
    private lateinit var jumpBottomBtn: TextView
    private lateinit var retryBar: LinearLayout
    private lateinit var retryLabel: TextView
    private lateinit var lockOverlay: FrameLayout
    private lateinit var decoyOverlay: FrameLayout
    private lateinit var undoClearPill: TextView
    private lateinit var rootFrameRef: FrameLayout
    private lateinit var choicesBar: LinearLayout
    private lateinit var inlineStrip: LinearLayout

    private val store by lazy { getSharedPreferences("magic_private", Context.MODE_PRIVATE) }
    private val conn by lazy { getSharedPreferences("magic_prefs", Context.MODE_PRIVATE) }
    private val api by lazy { PrivateApiClient(conn) }
    private lateinit var vaultMgr: PrivateVaultManager
    private lateinit var personaEd: PrivatePersonaEditor
    private lateinit var galleryOverlay: PrivateGalleryOverlay

    private var currentMood = ""
    private var currentTactic = ""
    private var currentTension = ""
    private var currentWant = ""
    private var currentSceneState = ""
    private var currentAmbient = ""
    private var currentArc = ""
    private var currentContradiction = ""
    private var currentHistoryPct = 0
    private var currentTimerLabel = ""
    private var currentConstraintWarn = ""
    private var lastMetaJson = JSONObject()
    private var currentScrimTop = 0xDA060914.toInt()
    private var currentScrimMid = 0xEC05070E.toInt()
    private var currentChips: List<String> = emptyList()
    private var currentBranchesCount = 0
    private var currentBranchesList = JSONArray()
    private var scriptIdx = 0
    private var scriptTotal = 0
    private var currentTurnCount = 0
    private var waitingSecondReady = false
    private var cast2Name = ""
    private var activeModelName = ""
    private var castModelsMap = JSONObject()
    private var currentRelationshipSheet = ""
    private var tts: TextToSpeech? = null
    private var ttsReady = false
    private var peekThought = false
    private var chromeCollapsed = false
    private var isLocked = false
    private var leftAppAt = 0L
    private var sessionActive = false
    private var isStreaming = false
    private var unansweredNudges = 0
    private var openerAttemptedForSession = false
    private var hudRefreshRetries = 0
    private var autoScrollLocked = false
    private var lastScrollChildHeight = 0
    private var isProgrammaticScroll = false
    private var activeSearchQuery = ""
    private var chipCategory = "All"
    private var lastClearedDraft = ""
    private var queuedOfflineMsg: String? = null
    private var queuedOfflineMsgId: String? = null
    @Volatile private var isSyncingHistory = false
    private var activeStreamControl: PrivateApiClient.StreamControl? = null
    private var shimmerAnimator: ValueAnimator? = null
    private var typingAnimator: ValueAnimator? = null
    private var typingBubble: TextView? = null
    private var lastBotBubble: TextView? = null
    private var lastUserBubble: TextView? = null
    private var lastUserText = ""
    private var lastTtftMs = 0
    private var lastTokS = 0.0
    private var backdropCycleIdx = 0
    private var lastShakeAt = 0L
    private var sensorManager: SensorManager? = null
    private var suppressDraftSave = false
    @Volatile private var pendingServerMirrorRestore = false
    private var currentSavedTitle = ""

    private val mainHandler = Handler(Looper.getMainLooper())
    private val idleRunnable = Runnable { triggerIdleNudge() }
    private val hudFollowupRunnable = Runnable { refreshHud(fromFollowup = true) }
    private val stopKeepAliveRunnable = Runnable { ThinkingKeepAliveService.stop(applicationContext) }

    private data class BubbleMeta(
        val turnIndex: Int,
        val isUser: Boolean,
        val rawText: String,
        val createdAtMs: Long,
        var showTimestamp: Boolean = false,
        val displayText: String = rawText,
        val speakerIdx: Int = 0,
        val speakerName: String = ""
    )

    private var onPicPicked: ((String) -> Unit)? = null
    private var onMultiPicsPicked: ((List<String>) -> Unit)? = null

    private fun handleSingleMediaUri(uri: Uri?) {
        if (uri == null) return
        val cb = onPicPicked ?: return
        status.text = "Importing media…"
        Thread {
            val (path, err) = PrivateMediaHelper.copyMediaToVault(this, uri)
            runOnUiThread {
                if (isFinishing || isDestroyed) return@runOnUiThread
                if (err.isNotEmpty()) status.text = err
                if (path.isNotEmpty()) cb(path)
            }
        }.start()
    }

    private fun handleMultiMediaUris(uris: List<Uri>) {
        if (uris.isEmpty()) return
        val cb = onMultiPicsPicked ?: return
        status.text = "Importing ${uris.size} media item(s)…"
        Thread {
            val saved = ArrayList<String>()
            var lastErr = ""
            for (u in uris) {
                val (path, err) = PrivateMediaHelper.copyMediaToVault(this, u)
                if (path.isNotEmpty()) saved.add(path)
                else if (err.isNotEmpty()) lastErr = err
            }
            runOnUiThread {
                if (isFinishing || isDestroyed) return@runOnUiThread
                if (saved.isNotEmpty()) {
                    cb(saved)
                    if (lastErr.isNotEmpty()) status.text = lastErr
                } else if (lastErr.isNotEmpty()) {
                    status.text = lastErr
                }
            }
        }.start()
    }

    private val picPicker = registerForActivityResult(ActivityResultContracts.GetContent()) { uri ->
        handleSingleMediaUri(uri)
    }
    private val multiPicPicker = registerForActivityResult(ActivityResultContracts.GetMultipleContents()) { uris ->
        handleMultiMediaUris(uris)
    }
    private val multiGifPicker = registerForActivityResult(ActivityResultContracts.GetMultipleContents()) { uris ->
        handleMultiMediaUris(uris)
    }
    private val multiVideoPicker = registerForActivityResult(ActivityResultContracts.GetMultipleContents()) { uris ->
        handleMultiMediaUris(uris)
    }
    private val mediaDocPicker = registerForActivityResult(ActivityResultContracts.OpenMultipleDocuments()) { uris ->
        handleMultiMediaUris(uris)
    }
    private val scriptImporter = registerForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        if (uri != null) importScriptFromUri(uri)
    }
    private var onStoryFilePicked: ((String, String) -> Unit)? = null
    private val storyFileImporter = registerForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        if (uri == null) return@registerForActivityResult
        val cb = onStoryFilePicked; onStoryFilePicked = null
        if (cb == null) return@registerForActivityResult
        Thread {
            val text = try {
                val bytes = contentResolver.openInputStream(uri)?.use { it.readBytes() } ?: ByteArray(0)
                if (bytes.size > 3 && bytes[0] == 0x50.toByte() && bytes[1] == 0x4B.toByte()) docxText(bytes) else bytes.toString(Charsets.UTF_8)
            } catch (_: Exception) { "" }
            val fn = uri.lastPathSegment?.substringAfterLast('/')?.substringBeforeLast('.')?.trim().orEmpty().ifEmpty { "Uploaded Story" }
            runOnUiThread {
                if (text.isBlank()) status.text = "Couldn't read story file."
                else cb(fn, text.take(18000))
            }
        }.start()
    }
    private var pendingExportBytes: ByteArray? = null
    private val docExporter = registerForActivityResult(ActivityResultContracts.CreateDocument("*/*")) { uri ->
        val data = pendingExportBytes; pendingExportBytes = null
        if (uri == null || data == null) return@registerForActivityResult
        try {
            contentResolver.openOutputStream(uri)?.use { it.write(data) }
            status.text = "Exported cleanly."
        } catch (e: Exception) {
            status.text = "Export failed: ${e.message}"
        }
    }
    private var pendingVaultExport: String? = null
    private val vaultExporter = registerForActivityResult(ActivityResultContracts.CreateDocument("application/json")) { uri ->
        val data = pendingVaultExport; pendingVaultExport = null
        if (uri == null || data == null) return@registerForActivityResult
        try {
            contentResolver.openOutputStream(uri)?.use { it.write(data.toByteArray()) }
            status.text = "Encrypted vault backed up."
        } catch (e: Exception) {
            status.text = "Vault backup failed: ${e.message}"
        }
    }
    private val vaultImporter = registerForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        if (uri != null) promptRestoreVault(uri)
    }
    private val personaImporter = registerForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        if (uri != null) importPersona(uri)
    }
    private val personaReplacer = registerForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        if (uri != null) importPersona(uri, replaceCurrent = true)
    }
    private var pendingPersonaExport: String? = null
    private val personaExporter = registerForActivityResult(ActivityResultContracts.CreateDocument("application/json")) { uri ->
        val data = pendingPersonaExport; pendingPersonaExport = null
        if (uri == null || data == null) return@registerForActivityResult
        try {
            contentResolver.openOutputStream(uri)?.use { it.write(data.toByteArray()) }
            status.text = "Persona exported."
        } catch (e: Exception) {
            status.text = "Export failed: ${e.message}"
        }
    }
    private var pendingDocxLines: List<String>? = null
    private val docxExporter = registerForActivityResult(ActivityResultContracts.CreateDocument("application/vnd.openxmlformats-officedocument.wordprocessingml.document")) { uri ->
        val lines = pendingDocxLines; pendingDocxLines = null
        if (uri == null || lines == null) return@registerForActivityResult
        val ok = PrivateDocxTools.writeDocxToUri(this, uri, lines)
        status.text = if (ok) "Saved .docx file cleanly." else "Couldn't write .docx."
    }
    private val voiceLauncher = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { res ->
        if (res.resultCode == Activity.RESULT_OK) {
            val spoke = res.data?.getStringArrayListExtra(RecognizerIntent.EXTRA_RESULTS)?.firstOrNull()?.trim()
            if (!spoke.isNullOrEmpty()) {
                val cur = input.text.toString()
                val next = if (cur.isBlank()) spoke else "$cur $spoke"
                input.setText(next)
                input.setSelection(next.length)
            }
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        PrivateDiagnostics.installCrashLogger(this)
        window.setFlags(WindowManager.LayoutParams.FLAG_SECURE, WindowManager.LayoutParams.FLAG_SECURE)
        WindowCompat.setDecorFitsSystemWindows(window, false)
        title = "Private mode"
        api.offlineStealthMode = store.getBoolean("offline_stealth", false)
        tts = TextToSpeech(applicationContext) { st ->
            if (st == TextToSpeech.SUCCESS) {
                tts?.language = Locale.US
                ttsReady = true
            }
        }

        vaultMgr = PrivateVaultManager(this, store, api)
        personaEd = PrivatePersonaEditor(
            this, presets, api, ::picsOf,
            launchSinglePic = { cb -> onPicPicked = cb; picPicker.launch("image/*") },
            launchMultiPics = { cb -> onMultiPicsPicked = cb; multiPicPicker.launch("image/*") },
            launchMultiGifs = { cb -> onMultiPicsPicked = cb; multiGifPicker.launch("image/gif") },
            launchMultiVideos = { cb -> onMultiPicsPicked = cb; multiVideoPicker.launch("video/*") },
            launchMediaFiles = { cb -> onMultiPicsPicked = cb; mediaDocPicker.launch(arrayOf("image/*", "video/*")) }
        )

        val d = resources.displayMetrics.density
        val pad = (16 * d).toInt()

        val edit = Button(this).apply { text = "Edit"; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text)); setOnClickListener { editPersona(selected()) } }
        val add = Button(this).apply { text = "New"; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text)); setOnClickListener { editPersona(-1) } }
        val vaultBtn = Button(this).apply { text = "Vault"; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text)); setOnClickListener { showVaultRootMenu() } }
        val hideBtn = Button(this).apply {
            text = "\ud83d\udd12"
            setBackgroundResource(R.drawable.bg_pill_p)
            setTextColor(getColor(R.color.pv_text))
            setOnClickListener { lockNow() }
            setOnLongClickListener { openSecurityMenu(); true }
        }
        girlsBtn = Button(this).apply {
            text = "Girls"; isAllCaps = false; maxLines = 1
            ellipsize = android.text.TextUtils.TruncateAt.END
            gravity = Gravity.CENTER_VERTICAL or Gravity.START
            setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text))
            setOnClickListener { showPersonaPicker() }
        }
        healthDot = TextView(this).apply {
            text = "\u25cf"
            textSize = 14f
            setTextColor(0xFF93A1BC.toInt())
            setPadding((6 * d).toInt(), 0, (6 * d).toInt(), 0)
            setOnClickListener { pingServerHealth(toastFeedback = true) }
        }
        val top = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setBackgroundResource(R.drawable.bg_card_p)
            val cp = (8 * d).toInt()
            setPadding(cp, cp, cp, cp)
            addView(healthDot)
            addView(girlsBtn, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
            addView(edit); addView(add); addView(vaultBtn); addView(hideBtn)
        }

        saveBtn = Button(this).apply { text = "Save"; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text)); setOnClickListener { saveStory() } }
        savedBtn = Button(this).apply { text = "Saved"; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text)); setOnClickListener { openSavedBrowser() } }
        val rerollBtn = Button(this).apply { text = "Re-roll"; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text)); setOnClickListener { reroll(null) } }
        val contBtn = Button(this).apply { text = "Continue"; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text)); setOnClickListener { continueReply() } }
        val summonBtn = Button(this).apply { text = "Bring her in"; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text)); setOnClickListener { summon() } }
        val actions = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            addView(saveBtn); addView(savedBtn); addView(rerollBtn); addView(contBtn); addView(summonBtn)
        }

        avatar = ImageView(this).apply { visibility = View.GONE; scaleType = ImageView.ScaleType.CENTER_CROP; setBackgroundResource(R.drawable.bg_avatar_p); clipToOutline = true }
        avatar2 = ImageView(this).apply { visibility = View.GONE; scaleType = ImageView.ScaleType.CENTER_CROP; setBackgroundResource(R.drawable.bg_avatar_p); clipToOutline = true }
        avatar3 = ImageView(this).apply { visibility = View.GONE; scaleType = ImageView.ScaleType.CENTER_CROP; setBackgroundResource(R.drawable.bg_avatar_p); clipToOutline = true }
        val avSz = (92 * d).toInt()
        val avatarRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            setPadding(0, pad / 3, 0, 0)
            addView(avatar, LinearLayout.LayoutParams(avSz, avSz).apply { rightMargin = pad / 2 })
            addView(avatar2, LinearLayout.LayoutParams(avSz, avSz).apply { rightMargin = pad / 2 })
            addView(avatar3, LinearLayout.LayoutParams(avSz, avSz))
        }

        personaName = TextView(this).apply { textSize = 24f; setTextColor(getColor(R.color.pv_accent)) }
        moodBadge = TextView(this).apply {
            text = "\u25cf Bold \u25be"
            textSize = 12f; visibility = View.VISIBLE; setTextColor(getColor(R.color.pv_text))
            setPadding((10 * d).toInt(), (4 * d).toInt(), (10 * d).toInt(), (4 * d).toInt())
            setOnClickListener { showTacticSwitchDialog() }
            setOnLongClickListener {
                val activeLabel = currentTactic.ifEmpty { currentMood }.ifEmpty { "Bold" }
                val detail = if (currentTension.isNotEmpty()) "$activeLabel · tension: $currentTension" else activeLabel
                status.text = if (currentWant.isNotEmpty()) "Tactic/Mood: $detail  ·  Thinking: $currentWant" else "Active tactic: $detail"
                true
            }
        }
        sceneBadge = TextView(this).apply {
            text = "Scene"; textSize = 11f; visibility = View.GONE
            setTextColor(getColor(R.color.pv_text_dim)); setBackgroundResource(R.drawable.bg_pill_p)
            setPadding((9 * d).toInt(), (4 * d).toInt(), (9 * d).toInt(), (4 * d).toInt())
            setOnClickListener { showSceneDialog() }
        }
        nudgeBadge = TextView(this).apply {
            textSize = 11f; setTextColor(getColor(R.color.pv_text_dim)); setBackgroundResource(R.drawable.bg_pill_p)
            setPadding((9 * d).toInt(), (4 * d).toInt(), (9 * d).toInt(), (4 * d).toInt())
            setOnClickListener { pickIdleNudgeDelay() }
        }
        updateNudgeBadge()
        collapseBtn = TextView(this).apply {
            text = "\u25b2"; textSize = 11f; setTextColor(getColor(R.color.pv_text_dim)); setBackgroundResource(R.drawable.bg_pill_p)
            setPadding((8 * d).toInt(), (4 * d).toInt(), (8 * d).toInt(), (4 * d).toInt())
            setOnClickListener { toggleChrome() }
        }
        val headerRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
            setPadding(0, pad / 4, 0, 0)
            addView(personaName, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
            addView(moodBadge, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { rightMargin = (5 * d).toInt() })
            addView(sceneBadge, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { rightMargin = (5 * d).toInt() })
            addView(nudgeBadge, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { rightMargin = (5 * d).toInt() })
            addView(collapseBtn)
        }
        tensionFill = View(this)
        tensionTrack = FrameLayout(this).apply {
            setBackgroundColor(0x22FFFFFF)
            addView(tensionFill, FrameLayout.LayoutParams(0, ViewGroup.LayoutParams.MATCH_PARENT))
        }
        val end = Button(this).apply {
            text = "End & forget"
            setBackgroundResource(R.drawable.bg_btn_danger); setTextColor(0xFFFFE3E3.toInt())
            setOnClickListener { endSession() }
        }
        chromePanel = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            addView(actions); addView(avatarRow); addView(end)
        }
        status = TextView(this).apply { textSize = 12f; setTextColor(getColor(R.color.pv_text_dim)); setPadding(0, pad / 4, 0, pad / 4) }

        // Inline Find bar (#17)
        findInput = EditText(this).apply {
            hint = "Find in chat…"
            textSize = 13f
            setTextColor(getColor(R.color.pv_text))
            setHintTextColor(getColor(R.color.pv_text_dim))
            addTextChangedListener(object : TextWatcher {
                override fun beforeTextChanged(s: CharSequence?, st: Int, c: Int, a: Int) {}
                override fun onTextChanged(s: CharSequence?, st: Int, b: Int, c: Int) {
                    activeSearchQuery = s?.toString()?.trim().orEmpty()
                    rerenderTranscriptFormatting()
                }
                override fun afterTextChanged(s: Editable?) {}
            })
        }
        val closeFind = Button(this).apply {
            text = "Done"; isAllCaps = false; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text))
            setOnClickListener {
                activeSearchQuery = ""
                findInput.setText("")
                findBar.visibility = View.GONE
                rerenderTranscriptFormatting()
            }
        }
        findBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL; visibility = View.GONE
            addView(findInput, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
            addView(closeFind)
        }

        val letHerBtn = Button(this).apply {
            text = "\u2728 Let her start"; isAllCaps = false
            setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text))
            setOnClickListener { openScene(force = true) }
        }
        startModeBtn = TextView(this).apply {
            textSize = 11f; setTextColor(getColor(R.color.pv_text_dim)); setBackgroundResource(R.drawable.bg_pill_p)
            setPadding((10 * d).toInt(), (6 * d).toInt(), (10 * d).toInt(), (6 * d).toInt())
            setOnClickListener {
                val curStart = store.getBoolean("she_starts_first", true)
                store.edit().putBoolean("she_starts_first", !curStart).apply()
                updateStartModeUi()
            }
        }
        emptyStarterBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
            setPadding(0, (4 * d).toInt(), 0, (4 * d).toInt())
            addView(letHerBtn, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { rightMargin = (8 * d).toInt() })
            addView(startModeBtn)
        }

        transcript = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            addOnLayoutChangeListener { _, _, _, _, _, _, _, _, _ ->
                val ch = height
                if (ch != lastScrollChildHeight) {
                    lastScrollChildHeight = ch
                    if (!autoScrollLocked) {
                        scrollToBottomIfUnlocked()
                    }
                }
            }
        }
        scroll = ScrollView(this).apply {
            addView(transcript)
            viewTreeObserver.addOnScrollChangedListener {
                val childH = transcript.height
                if (childH != lastScrollChildHeight) {
                    lastScrollChildHeight = childH
                    if (!autoScrollLocked) {
                        scrollToBottomIfUnlocked()
                    }
                    return@addOnScrollChangedListener
                }
                if (isProgrammaticScroll) return@addOnScrollChangedListener
                val bottomDist = childH - (scrollY + height)
                val lockedNow = bottomDist > (72 * d).toInt()
                if (lockedNow != autoScrollLocked) {
                    autoScrollLocked = lockedNow
                    jumpBottomBtn.visibility = if (lockedNow) View.VISIBLE else View.GONE
                }
            }
        }
        jumpBottomBtn = TextView(this).apply {
            text = "\u2193 Latest"
            textSize = 12f
            visibility = View.GONE
            setTextColor(getColor(R.color.pv_text))
            setBackgroundResource(R.drawable.bg_pill_p)
            setPadding((14 * d).toInt(), (7 * d).toInt(), (14 * d).toInt(), (7 * d).toInt())
            setOnClickListener {
                autoScrollLocked = false
                visibility = View.GONE
                scroll.post { scrollToBottomNow() }
            }
        }

        retryLabel = TextView(this).apply { textSize = 12f; setTextColor(0xFFFFC24B.toInt()) }
        val retryBtn = Button(this).apply {
            text = "Retry"; isAllCaps = false; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text))
            setOnClickListener { retryQueuedMessage() }
        }
        retryBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL; visibility = View.GONE
            addView(retryLabel, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
            addView(retryBtn)
        }

        thumbRow = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
        thumbScroll = HorizontalScrollView(this).apply { isHorizontalScrollBarEnabled = false; setPadding(0, (3 * d).toInt(), 0, (2 * d).toInt()); addView(thumbRow) }
        chipsRow = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
        chipsScroll = HorizontalScrollView(this).apply { isHorizontalScrollBarEnabled = false; setPadding(0, (4 * d).toInt(), 0, (6 * d).toInt()); addView(chipsRow) }

        undoClearPill = TextView(this).apply {
            text = "Undo clear draft"; textSize = 11f; visibility = View.GONE
            setTextColor(getColor(R.color.pv_accent)); setBackgroundResource(R.drawable.bg_pill_p)
            setPadding((10 * d).toInt(), (4 * d).toInt(), (10 * d).toInt(), (4 * d).toInt())
            setOnClickListener {
                if (lastClearedDraft.isNotEmpty()) {
                    input.setText(lastClearedDraft); input.setSelection(lastClearedDraft.length)
                    lastClearedDraft = ""; visibility = View.GONE
                }
            }
        }

        val inputSwipe = GestureDetector(this, object : GestureDetector.SimpleOnGestureListener() {
            override fun onFling(e1: MotionEvent?, e2: MotionEvent, vx: Float, vy: Float): Boolean {
                if (e1 != null && (e2.x - e1.x) > 120f && abs(vx) > 250f) {
                    val cur = input.text.toString()
                    if (cur.isNotEmpty()) {
                        lastClearedDraft = cur
                        input.setText("")
                        undoClearPill.visibility = View.VISIBLE
                        mainHandler.postDelayed({ undoClearPill.visibility = View.GONE }, 6000L)
                        return true
                    }
                }
                return false
            }
        })

        input = EditText(this).apply {
            hint = "Say something\u2026 (or @Name (quietly): …)"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_MULTI_LINE or InputType.TYPE_TEXT_FLAG_CAP_SENTENCES
            maxLines = 5
            setBackgroundResource(R.drawable.bg_input_p)
            setTextColor(getColor(R.color.pv_text))
            setHintTextColor(getColor(R.color.pv_text_dim))
            val ip = (16 * d).toInt()
            setPadding(ip, (12 * d).toInt(), ip, (12 * d).toInt())
            setOnTouchListener { _, ev -> inputSwipe.onTouchEvent(ev); false }
            addTextChangedListener(object : TextWatcher {
                override fun beforeTextChanged(s: CharSequence?, st: Int, c: Int, a: Int) {}
                override fun onTextChanged(s: CharSequence?, st: Int, b: Int, c: Int) {
                    if (s.isNullOrBlank()) scheduleIdleNudge() else cancelIdleNudge()
                    if (!suppressDraftSave) {
                        store.edit().putString("draft_${selected()}", s?.toString() ?: "").apply()
                    }
                }
                override fun afterTextChanged(s: Editable?) {}
            })
        }
        micBtn = TextView(this).apply {
            text = "\ud83c\udf99"; textSize = 18f; gravity = Gravity.CENTER
            setTextColor(getColor(R.color.pv_text_dim)); setBackgroundResource(R.drawable.bg_pill_p)
            setPadding((10 * d).toInt(), (10 * d).toInt(), (10 * d).toInt(), (10 * d).toInt())
            setOnClickListener { launchVoiceInput() }
        }
        send = Button(this).apply {
            text = "\u27a4"; textSize = 18f
            setBackgroundResource(R.drawable.bg_send_p); setTextColor(getColor(R.color.pv_bg))
            setOnClickListener {
                if (isStreaming) abortGeneration() else sendMessage()
            }
            setOnLongClickListener { if (!isStreaming) showDirectorCueDialog(); true }
        }
        val bottom = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
            addView(input, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
            addView(micBtn, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { leftMargin = (6 * d).toInt() })
            val ss = (50 * d).toInt()
            addView(send, LinearLayout.LayoutParams(ss, ss).apply { leftMargin = (6 * d).toInt() })
        }

        window.statusBarColor = Color.TRANSPARENT
        bigImage = ImageView(this).apply {
            visibility = View.GONE; adjustViewBounds = true; scaleType = ImageView.ScaleType.FIT_CENTER
            maxHeight = (resources.displayMetrics.heightPixels * 0.42f).toInt()
        }
        bigVideo = VideoView(this).apply {
            visibility = View.GONE
        }
        galleryFrame = FrameLayout(this).apply {
            visibility = View.GONE
            setPadding(0, (6 * d).toInt(), 0, (4 * d).toInt())
            addView(bigImage, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.CENTER))
            addView(bigVideo, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, (resources.displayMetrics.heightPixels * 0.40f).toInt(), Gravity.CENTER))
        }
        galleryCaption = TextView(this).apply {
            visibility = View.GONE; textSize = 12f; gravity = Gravity.CENTER
            setTextColor(getColor(R.color.pv_text_dim))
            setPadding(0, 0, 0, (4 * d).toInt())
        }
        val gPrev = Button(this).apply { text = "\u25c0"; isAllCaps = false; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text)); setOnClickListener { galleryOverlay.step(-1) } }
        val gNext = Button(this).apply { text = "\u25b6"; isAllCaps = false; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text)); setOnClickListener { galleryOverlay.step(1) } }
        val gMute = Button(this).apply { text = "\ud83d\udd07"; isAllCaps = false; visibility = View.GONE; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text)) }
        val gPin = Button(this).apply { text = "Set backdrop"; isAllCaps = false; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text)); setOnClickListener { pinCurrentGalleryBackdrop() } }
        val gClose = Button(this).apply { text = "Close"; isAllCaps = false; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text_dim)); setOnClickListener { galleryOverlay.close() } }
        galleryBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER; visibility = View.GONE
            setPadding(0, 0, 0, (6 * d).toInt())
            addView(gPrev); addView(gNext); addView(gMute); addView(gPin); addView(gClose)
        }
        galleryOverlay = PrivateGalleryOverlay(
            this, galleryFrame, bigImage, bigVideo, galleryBar, galleryCaption, gMute, gPin,
            loadCaptions = {
                try { JSONObject(store.getString("photo_captions", "{}")) } catch (_: Exception) { JSONObject() }
            },
            saveCaption = { path, cap ->
                val obj = try { JSONObject(store.getString("photo_captions", "{}")) } catch (_: Exception) { JSONObject() }
                if (cap.isEmpty()) obj.remove(path) else obj.put(path, cap)
                store.edit().putString("photo_captions", obj.toString()).apply()
            },
            onStatus = { status.text = it }
        )

        ambientBackdrop = ImageView(this).apply { scaleType = ImageView.ScaleType.CENTER_CROP; alpha = backdropAlpha(); visibility = View.GONE }
        ambientScrim = View(this)
        ambientVignette = View(this).apply {
            visibility = View.GONE
            background = GradientDrawable(
                GradientDrawable.Orientation.TOP_BOTTOM,
                intArrayOf(0x99000000.toInt(), Color.TRANSPARENT, Color.TRANSPARENT, 0xCC000000.toInt())
            )
        }

        val transcriptFrame = FrameLayout(this).apply {
            addView(scroll, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
            addView(jumpBottomBtn, FrameLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.BOTTOM or Gravity.END).apply {
                rightMargin = (8 * d).toInt(); bottomMargin = (10 * d).toInt()
            })
        }

        choicesBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            visibility = View.GONE
            setPadding(0, (4 * d).toInt(), 0, (4 * d).toInt())
        }
        inlineStrip = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            visibility = View.GONE
            setPadding(0, (2 * d).toInt(), 0, (4 * d).toInt())
            val sSave = Button(this@PrivateChatActivity).apply { text = "Save"; isAllCaps = false; textSize = 11f; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text)); setOnClickListener { saveStory() } }
            val sOoc = Button(this@PrivateChatActivity).apply { text = "OOC"; isAllCaps = false; textSize = 11f; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text)); setOnClickListener { showOocDialog() } }
            val sWard = Button(this@PrivateChatActivity).apply { text = "Outfit"; isAllCaps = false; textSize = 11f; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text)); setOnClickListener { showWardrobeDialog() } }
            val sPeek = Button(this@PrivateChatActivity).apply { text = "Thought"; isAllCaps = false; textSize = 11f; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text)); setOnClickListener { showPeekThoughtDialog() } }
            addView(sSave); addView(sOoc); addView(sWard); addView(sPeek)
        }

        val fgLayout = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, pad, pad, pad)
            addView(top)
            addView(headerRow)
            addView(tensionTrack, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, (3 * d).toInt()).apply { topMargin = (4 * d).toInt() })
            addView(chromePanel)
            addView(findBar)
            addView(galleryFrame, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT))
            addView(galleryCaption, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT))
            addView(galleryBar, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT))
            addView(status)
            addView(emptyStarterBar)
            addView(transcriptFrame, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f))
            addView(choicesBar)
            addView(retryBar)
            addView(thumbScroll)
            addView(chipsScroll)
            addView(inlineStrip)
            addView(undoClearPill)
            addView(bottom)
        }

        // Edge-to-edge WindowInsetsCompat (#1)
        ViewCompat.setOnApplyWindowInsetsListener(fgLayout) { v, insets ->
            val sys = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime())
            v.setPadding(pad + sys.left, (pad / 2) + sys.top, pad + sys.right, (pad / 2) + sys.bottom)
            insets
        }

        lockOverlay = buildLockOverlay()
        decoyOverlay = buildDecoyOverlay()

        val rootFrame = FrameLayout(this).apply {
            if (store.getBoolean("amoled_black", false)) setBackgroundColor(Color.BLACK) else setBackgroundResource(R.drawable.bg_private)
            addView(ambientBackdrop, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
            addView(ambientScrim, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
            addView(ambientVignette, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
            addView(fgLayout, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
            addView(lockOverlay, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
            addView(decoyOverlay, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        }
        rootFrameRef = rootFrame
        setContentView(rootFrame)

        ensureNoMedia()
        reconcileSavedPersonasOnLoad()
        PrivateCryptoVault.maybeRunDailyBackup(this, store, personas().toString())
        refreshPersonas()
        restoreDraftFor(selected())
        applyParanoidUiVisibility()
        applyBackdropEffects()
        renderThumbBar()
        renderChips()
        updateStartModeUi()
        updateAmbientScrim(effectiveAccent(currentPersona() ?: JSONObject()))
        if (personas().length() == 0) editPersona(-1)
        status.text = "Nothing here is saved. End & forget wipes the story on the desktop and here."
        if (hasLockPin()) lockNow(promptImmediately = true)
        pingServerHealth(toastFeedback = false)
        if (store.getBoolean("wipe_on_task_removed", false)) {
            try { startService(Intent(this, PrivateWipeService::class.java)) } catch (_: Exception) {}
        }
        checkStatus()
    }

    private fun buildLockOverlay(): FrameLayout {
        val lockTitle = TextView(this).apply {
            text = "Private space locked"; textSize = 20f; setTextColor(getColor(R.color.pv_text)); gravity = Gravity.CENTER
        }
        val unlockBtn = Button(this).apply {
            text = "Unlock"; isAllCaps = false; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text))
            setOnClickListener { promptUnlock() }
        }
        val lockInner = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL; gravity = Gravity.CENTER
            addView(lockTitle)
            addView(unlockBtn, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { topMargin = (16 * resources.displayMetrics.density).toInt() })
        }
        return FrameLayout(this).apply {
            setBackgroundColor(0xFF05070E.toInt()); visibility = View.GONE; isClickable = true; isFocusable = true
            addView(lockInner, FrameLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.CENTER))
        }
    }

    private fun buildDecoyOverlay(): FrameLayout {
        val title = TextView(this).apply {
            text = "Quick Scratchpad"; textSize = 20f; setTextColor(getColor(R.color.pv_text))
            setPadding(0, 0, 0, 12)
        }
        val notes = EditText(this).apply {
            hint = "Grocery list / reminders…"
            minLines = 10
            gravity = Gravity.TOP
            val pool = PrivateBubbleFormatter.decoyNotesPool()
            val rotIdx = (store.getInt("decoy_rotate_idx", 0) + 1) % pool.size
            store.edit().putInt("decoy_rotate_idx", rotIdx).apply()
            setText(store.getString("decoy_notes", pool[rotIdx]))
            setTextColor(getColor(R.color.pv_text))
        }
        val exitBtn = Button(this).apply {
            text = "Save & Close"; isAllCaps = false; setBackgroundResource(R.drawable.bg_pill_p); setTextColor(getColor(R.color.pv_text_dim))
            setOnClickListener {
                store.edit().putString("decoy_notes", notes.text.toString()).apply()
                finish()
            }
        }
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            val p = (24 * resources.displayMetrics.density).toInt()
            setPadding(p, p * 2, p, p)
            addView(title); addView(notes, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f)); addView(exitBtn)
        }
        return FrameLayout(this).apply {
            setBackgroundColor(0xFF05070E.toInt()); visibility = View.GONE; isClickable = true; isFocusable = true
            addView(box, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        }
    }

    override fun onResume() {
        super.onResume()
        val timeout = store.getLong("auto_lock_timeout_ms", 120_000L)
        if (hasLockPin() && timeout >= 0L && leftAppAt > 0L && (System.currentTimeMillis() - leftAppAt) >= timeout && !isLocked) {
            lockNow(promptImmediately = true)
        }
        leftAppAt = 0L
        registerShakeSensorIfEnabled()
        scheduleIdleNudge()
        if (!isLocked && !isStreaming && !pendingServerMirrorRestore && api.hasServerConfig()) {
            syncMissingTurnsFromServer()
        }
    }

    override fun onStop() {
        leftAppAt = System.currentTimeMillis()
        super.onStop()
    }

    override fun onPause() {
        super.onPause()
        if (::galleryOverlay.isInitialized) galleryOverlay.pausePlayback()
        cancelIdleNudge()
        mainHandler.removeCallbacks(hudFollowupRunnable)
        sensorManager?.unregisterListener(this)
    }

    override fun onDestroy() {
        if (::galleryOverlay.isInitialized) galleryOverlay.close()
        cancelIdleNudge()
        mainHandler.removeCallbacks(hudFollowupRunnable)
        shimmerAnimator?.cancel()
        typingAnimator?.cancel()
        tts?.stop()
        tts?.shutdown()
        tts = null
        sensorManager?.unregisterListener(this)
        super.onDestroy()
    }

    private fun voiceProfileFor(speakerIdx: Int): Pair<Float, Float> = when (speakerIdx) {
        2 -> 1.18f to 1.04f
        3 -> 0.94f to 0.96f
        else -> 1.04f to 0.98f
    }

    private fun cleanForTts(raw: String, speakerName: String): String {
        val noTag = PrivateBubbleFormatter.stripLeadingSpeakerTag(raw, speakerName)
        return PrivateBubbleFormatter.cleanModelLeaks(noTag)
            .replace(Regex("\\[Option [AB]:[^\\]]+\\]", RegexOption.IGNORE_CASE), "")
            .replace("*", "")
            .replace(Regex("\\s+"), " ")
            .trim()
    }

    private fun speakSingleSegment(text: String, speakerIdx: Int, flush: Boolean = true, speakerName: String = "") {
        val engine = tts ?: return
        if (!ttsReady) return
        val spoken = cleanForTts(text, speakerName)
        if (spoken.isEmpty()) return
        val (pitch, rate) = voiceProfileFor(speakerIdx)
        engine.setPitch(pitch)
        engine.setSpeechRate(rate)
        engine.speak(
            spoken,
            if (flush) TextToSpeech.QUEUE_FLUSH else TextToSpeech.QUEUE_ADD,
            null,
            "pv-seg-$speakerIdx-${System.nanoTime()}"
        )
    }

    private fun speakTurnBySpeaker(rawTurnText: String) {
        val cur = currentPersona() ?: return
        val pairs = speakerPairsFor(cur)
        val (cleanBody, _) = PrivateBubbleFormatter.extractTwoPaths(rawTurnText)
        val segs = if (pairs.size >= 2) {
            PrivateBubbleFormatter.splitSpeakerSegments(cleanBody, pairs.map { it.first })
        } else {
            emptyList()
        }
        if (segs.isEmpty()) {
            speakSingleSegment(cleanBody, 1, flush = true, speakerName = pairs.firstOrNull()?.first.orEmpty())
            return
        }
        segs.forEachIndexed { idx, seg ->
            speakSingleSegment(seg.text, seg.speakerIndex.coerceAtLeast(1), flush = (idx == 0), speakerName = seg.speakerName)
        }
    }

    // ---------------------------------------------------------- Shake-to-hide (#30)

    private fun registerShakeSensorIfEnabled() {
        val lvl = store.getInt("shake_hide_level", 0)
        val flip = store.getBoolean("flip_to_lock", false)
        sensorManager?.unregisterListener(this)
        if ((lvl <= 0 && !flip) || !hasLockPin()) return
        val sm = getSystemService(Context.SENSOR_SERVICE) as? SensorManager ?: return
        sensorManager = sm
        sm.getDefaultSensor(Sensor.TYPE_ACCELEROMETER)?.let { acc ->
            sm.registerListener(this, acc, SensorManager.SENSOR_DELAY_UI)
        }
    }

    override fun onSensorChanged(event: SensorEvent?) {
        val ev = event ?: return
        if (ev.sensor.type != Sensor.TYPE_ACCELEROMETER || isLocked) return
        val lvl = store.getInt("shake_hide_level", 0)
        val flip = store.getBoolean("flip_to_lock", false)
        val now = System.currentTimeMillis()
        if (flip && ev.values[2] < -8.2f && now - lastShakeAt > 1500L) {
            lastShakeAt = now
            runOnUiThread { if (!isFinishing && !isDestroyed) lockNow(promptImmediately = false) }
            return
        }
        if (lvl <= 0) return
        val gx = ev.values[0] / SensorManager.GRAVITY_EARTH
        val gy = ev.values[1] / SensorManager.GRAVITY_EARTH
        val gz = ev.values[2] / SensorManager.GRAVITY_EARTH
        val gForce = sqrt(gx * gx + gy * gy + gz * gz)
        val threshold = if (lvl >= 2) 2.05f else 2.65f
        if (gForce > threshold && now - lastShakeAt > 1200L) {
            lastShakeAt = now
            runOnUiThread { if (!isFinishing && !isDestroyed) lockNow(promptImmediately = false) }
        }
    }

    override fun onAccuracyChanged(sensor: Sensor?, accuracy: Int) {}

    // ---------------------------------------------------------- Personas (#51-60)

    private fun personas(): JSONArray = try {
        val raw = PrivateCryptoVault.getProtectedString(store, "personas", "[]")
        JSONArray(raw)
    } catch (_: Exception) { JSONArray() }

    private fun savePersonasArray(arr: JSONArray) {
        PrivateCryptoVault.putProtectedString(store, "personas", arr.toString())
    }

    private fun reconcileSavedPersonasOnLoad() {
        val list = personas()
        if (list.length() == 0) return
        var anyChanged = false
        for (i in 0 until list.length()) {
            val cur = list.optJSONObject(i) ?: continue
            val (reconciled, changed) = PrivatePersonaParser.reconcilePersonaJson(cur)
            if (changed) {
                list.put(i, reconciled)
                anyChanged = true
            }
        }
        if (anyChanged) savePersonasArray(list)
    }

    private fun selected(): Int = store.getInt("selected", 0)

    private fun restoreDraftFor(idx: Int) {
        suppressDraftSave = true
        val draft = store.getString("draft_$idx", "").orEmpty()
        input.setText(draft)
        if (draft.isNotEmpty()) input.setSelection(draft.length)
        suppressDraftSave = false
    }

    private fun refreshPersonas(select: Int = store.getInt("selected", 0)) {
        val list = personas()
        if (list.length() == 0) {
            girlsBtn.text = "New"
            currentTactic = ""
            updateMoodUi(currentMood, currentTension)
            return
        }
        val idx = select.coerceIn(0, list.length() - 1)
        store.edit().putInt("selected", idx).apply()
        val p = list.getJSONObject(idx)
        girlsBtn.text = p.optString("name").ifEmpty { "Girl" }
        currentTactic = p.optCleanString("tactic", "").trim()
        showAvatar(idx)
        updateMoodUi(currentMood, currentTension)
    }

    private fun mkPreset(name: String, age: String, hair: String, skin: String, eyes: String,
                         clothes: String, setting: String, kinks: String, scenario: String,
                         preset: String, intensity: Int = 55, pace: Int = 45): JSONObject =
        JSONObject().put("name", name).put("preset", preset).put("intensity", intensity).put("pace", pace)
            .put("lead_mode", "shared")
            .put("character", JSONObject().put("age", age).put("hair", hair).put("skin", skin)
                .put("eyes", eyes).put("clothes", clothes).put("setting", setting).put("kinks", kinks))
            .put("scenario", scenario)

    private fun characterPresets(): List<Pair<String, JSONObject>> = listOf(
        "Elena (Teasing & playful, night bar)" to mkPreset(
            "Elena", "25", "dark brown", "olive", "hazel",
            "black satin slip dress", "Quiet corner booth in a dark cocktail bar",
            "slow teasing, whispers in your ear, confident banter",
            "You spotted each other across the room twenty minutes ago and she finally slides into your booth.",
            "Flirty, Playful", intensity = 55, pace = 35
        ),
        "Sloane (Dominant & dark, corner office)" to mkPreset(
            "Sloane", "29", "jet black", "fair", "grey",
            "tailored black blazer, silk camisole, pencil skirt", "Empty glass-walled office after midnight",
            "taking charge, quiet orders, teasing restraint",
            "Everyone else went home hours ago. She locks the door and tells you to stay.",
            "Dark & intense, Dominant", intensity = 75, pace = 55
        ),
        "Hannah (Warm & slow-burn, rainy cabin)" to mkPreset(
            "Hannah", "24", "warm auburn", "freckled fair", "green",
            "oversized flannel shirt over shorts", "Wood-stove cabin with rain on the tin roof",
            "slow touches, skin warmth, unhurried build-up",
            "Rain pinned you both inside for the night with two glasses of whiskey and a wool blanket.",
            "Romantic, Sweet & caring", intensity = 50, pace = 25
        )
    ) + PrivateHomeCast.items()

    private fun showPersonaPicker() {
        val list = personas()
        val folders = LinkedHashSet<String>().apply { add("All") }
        for (i in 0 until list.length()) {
            val f = list.getJSONObject(i).optString("folder", "").trim()
            if (f.isNotEmpty()) folders.add(f)
        }
        if (folders.size > 1) {
            val folderList = folders.toList()
            AlertDialog.Builder(this).setTitle("Filter roster by folder")
                .setItems(folderList.toTypedArray()) { _, fw ->
                    showPersonaPickerForFolder(if (fw == 0) "" else folderList[fw])
                }.show()
        } else {
            showPersonaPickerForFolder("")
        }
    }

    private fun showPersonaPickerForFolder(folderFilter: String) {
        val list = personas()
        if (list.length() == 0) { editPersona(-1); return }
        val indices = ArrayList<Int>()
        val labels = ArrayList<String>()
        for (i in 0 until list.length()) {
            val o = list.getJSONObject(i)
            val f = o.optString("folder", "").trim()
            if (folderFilter.isNotEmpty() && !f.equals(folderFilter, ignoreCase = true)) continue
            indices.add(i)
            val nm = o.optString("name").ifEmpty { "Girl ${i + 1}" }
            val favStar = if (o.optBoolean("favorite", false)) "\u2605 " else ""
            val tag = if (f.isNotEmpty()) " [$f]" else ""
            val statRuns = store.getInt("stat_runs_${nm.lowercase()}", 0)
            val statLbl = if (statRuns > 0) " · ${statRuns}t" else ""
            val ageLbl = o.optCleanString("age", "").trim().takeIf { it.isNotEmpty() }?.let { " · age $it" }.orEmpty()
            labels.add(if (i == selected()) "\u2713 $favStar$nm$tag$ageLbl$statLbl" else "$favStar$nm$tag$ageLbl$statLbl")
        }
        if (labels.isEmpty()) { status.text = "No personas in $folderFilter."; return }
        if (folderFilter.isEmpty()) {
            val order = indices.indices.sortedByDescending { list.getJSONObject(indices[it]).optLong("last_used", 0) }
            val newIdx = order.map { indices[it] }
            val newLab = order.map { labels[it] }
            indices.clear(); indices.addAll(newIdx)
            labels.clear(); labels.addAll(newLab)
        }
        val dlg = AlertDialog.Builder(this).setTitle("Your girls")
            .setItems(labels.toTypedArray()) { _, which ->
                val realIdx = indices[which]
                choosePersona(realIdx, list.getJSONObject(realIdx).optString("name").ifEmpty { "her" })
            }
            .setNeutralButton("Batch Delete / ★") { _, _ ->
                val checked = BooleanArray(indices.size)
                AlertDialog.Builder(this).setTitle("Select girls to ★ Fav or Delete")
                    .setMultiChoiceItems(labels.toTypedArray(), checked) { _, w, c -> checked[w] = c }
                    .setPositiveButton("Toggle ★ Fav") { _, _ ->
                        val all = personas()
                        for (j in indices.indices) if (checked[j]) {
                            val o = all.getJSONObject(indices[j])
                            o.put("favorite", !o.optBoolean("favorite", false))
                        }
                        savePersonasArray(all); refreshPersonas(selected())
                    }
                    .setNeutralButton("Delete Selected") { _, _ ->
                        val drop = HashSet<Int>()
                        for (j in indices.indices) if (checked[j]) drop.add(indices[j])
                        val all = personas(); val kept = JSONArray()
                        for (i in 0 until all.length()) if (i !in drop) kept.put(all.getJSONObject(i))
                        savePersonasArray(kept); refreshPersonas(0); renderThumbBar()
                        status.text = "Deleted ${drop.size} girl(s)."
                    }
                    .setNegativeButton("Cancel", null).show()
            }
            .setNegativeButton("Cancel", null)
            .create()
        dlg.listView.setOnItemLongClickListener { _, _, which, _ ->
            dlg.dismiss()
            val realIdx = indices[which]
            confirmDeletePersona(realIdx, list.getJSONObject(realIdx).optString("name").ifEmpty { "her" })
            true
        }
        dlg.show()
    }

    private fun choosePersona(index: Int, name: String) {
        val prev = selected()
        if (index == prev) return
        val doSwitch = {
            store.edit().putInt("selected", index).apply()
            refreshPersonas(index)
            restoreDraftFor(index)
            renderChips()
            renderThumbBar()
            val switchedP = currentPersona()
            val willOpenScene = !sessionActive && transcript.childCount == 0 && !isStreaming &&
                store.getBoolean("she_starts_first", true)
            if (switchedP?.optBoolean("unfiltered") == true) {
                val mTag = switchedP.optCleanString("unfiltered_model").ifEmpty { "unfiltered" }
                status.text = "Switched to $name · warming $mTag…"
                if (!willOpenScene) warmSelectedPersona(switchedP)
            } else {
                status.text = "Switched to $name."
            }
            if (!sessionActive && transcript.childCount == 0 && !isStreaming) {
                openerAttemptedForSession = false
                openScene()
            }
        }
        if (transcript.childCount > 0) {
            AlertDialog.Builder(this).setTitle("Switch to $name?")
                .setMessage("Start a new story with $name? Tap End & forget first if you want her fresh, or Continue to carry over.")
                .setPositiveButton("Switch") { _, _ -> doSwitch() }
                .setNeutralButton("End current & switch") { _, _ ->
                    Thread { api.call("/private/end", "POST", null) }.start()
                    transcript.removeAllViews(); sessionActive = false; lastBotBubble = null; lastUserBubble = null; openerAttemptedForSession = false
                    currentSavedTitle = ""; pendingServerMirrorRestore = false
                    doSwitch()
                }
                .setNegativeButton("Keep current", null).show()
        } else doSwitch()
    }

    private fun confirmDeletePersona(index: Int, name: String) {
        AlertDialog.Builder(this).setTitle("Delete $name?")
            .setMessage("Removes $name from this phone. Can't be undone.")
            .setPositiveButton("Delete") { _, _ ->
                val list = personas(); val kept = JSONArray()
                for (i in 0 until list.length()) if (i != index) kept.put(list.getJSONObject(i))
                savePersonasArray(kept)
                refreshPersonas(0); renderThumbBar()
                status.text = "Deleted $name."
            }
            .setNegativeButton("Keep", null).show()
    }

    private fun editPersona(index: Int) {
        val list = personas()
        personaEd.openEditor(
            index, list, store.getBoolean("paranoid_mode", false),
            onSave = { p, at ->
                val updated = personas()
                updated.put(at, p)
                savePersonasArray(updated)
                store.edit().putInt("selected", at).apply()
                refreshPersonas(at)
                renderChips()
                renderThumbBar()
                val willOpenScene = !sessionActive && transcript.childCount == 0 && !isStreaming &&
                    store.getBoolean("she_starts_first", true)
                if (!willOpenScene) warmSelectedPersona(p)
                if (p.optBoolean("unfiltered")) {
                    val mTag = p.optCleanString("unfiltered_model").ifEmpty { "unfiltered" }
                    status.text = "Saved ${p.optCleanString("name")} · loading $mTag…"
                }
                if (!sessionActive && transcript.childCount == 0 && !isStreaming) {
                    openerAttemptedForSession = false
                    openScene()
                }
            },
            onClone = { cloned ->
                val updated = personas()
                val newIdx = updated.length()
                updated.put(newIdx, cloned)
                savePersonasArray(updated)
                refreshPersonas(newIdx)
                status.text = "Cloned ${cloned.optString("name")}."
            },
            onStatus = { status.text = it },
            onExportDocx = { p ->
                val nm = p.optString("name", "persona").replace(Regex("[^A-Za-z0-9_-]"), "_").ifEmpty { "persona" }
                pendingDocxLines = PrivateDocxTools.buildPersonaExportLines(p)
                docxExporter.launch("$nm.docx")
            }
        )
    }

    // ---------------------------------------------------------- Vault Hub Menu & Security

    private fun showVaultRootMenu() {
        val paranoid = store.getBoolean("paranoid_mode", false)
        val curAlpha = backdropAlpha()
        val alphaLbl = if (curAlpha <= 0.01f) "Off" else "${(curAlpha * 100).toInt()}%"
        val items = ArrayList<String>().apply {
            add("🔍 Search active chat")
            add("🎬 Scene")
            add("📚 Stories")
            add("👤 Personas")
            add("🎨 Look & Backdrop ($alphaLbl)")
            add("🔒 Vault & Privacy")
            if (!paranoid) {
                add("💾 Export / Restore Vault Backup")
            }
        }
        AlertDialog.Builder(this).setTitle("Chat & Vault Menu")
            .setItems(items.toTypedArray()) { _, w ->
                when (items[w]) {
                    "🔍 Search active chat" -> {
                        findBar.visibility = View.VISIBLE
                        findInput.requestFocus()
                    }
                    "🎬 Scene" -> openSceneHub()
                    "📚 Stories" -> openStoriesHubDialog()
                    "👤 Personas" -> {
                        AlertDialog.Builder(this).setTitle("Personas")
                            .setItems(arrayOf("Load original sample character", "Import / Export persona (.json / .docx)")) { _, pw ->
                                if (pw == 0) showSampleCharacters() else promptPersonaImportExport()
                            }.setNegativeButton("Cancel", null).show()
                    }
                    "🎨 Look & Backdrop ($alphaLbl)" -> vaultMgr.openAppearanceDialog {
                        applyBackdropEffects()
                        showAvatar(selected())
                        rerenderTranscriptFormatting()
                    }
                    "🔒 Vault & Privacy" -> {
                        AlertDialog.Builder(this).setTitle("Privacy & Vault Tools")
                            .setItems(arrayOf(
                                "Security, PIN & Decoy",
                                "Memory editor (view / edit saved facts)",
                                "Branch tree & checkpoints ($currentBranchesCount)",
                                "Bookmarks (starred quotes)",
                                "Diagnostics, Lorebook & Backups",
                                "Clean unreferenced vault photos",
                                "Private Rules (YAML)"
                            )) { _, sw ->
                                when (sw) {
                                    0 -> openSecurityMenu()
                                    1 -> vaultMgr.openMemoryEditor(currentPersona()?.optString("name", "").orEmpty()) { status.text = it }
                                    2 -> vaultMgr.showBranchTreeDialog(
                                        currentTurnCount, currentBranchesList,
                                        onSwitchBranch = { switchBranchByIdx(it) },
                                        onCheckpoints = { showCheckpointsPicker() }
                                    )
                                    3 -> showBookmarksDialog()
                                    4 -> vaultMgr.openVaultToolsMenu(
                                        personas = personas(),
                                        activePersona = currentPersona()?.let { buildPersona(it) },
                                        hasPin = hasLockPin(),
                                        onPersonasUpdated = { refreshPersonas(selected()); renderThumbBar() },
                                        onExportBlankTemplate = {
                                            pendingDocxLines = PrivateDocxTools.buildBlankTemplateLines()
                                            docxExporter.launch("Persona_Template.docx")
                                        },
                                        onGlobalSearchOpenStory = { _ -> openSavedBrowser() },
                                        onStatus = { status.text = it }
                                    )
                                    5 -> vaultMgr.cleanOrphanPhotos(personas()) { status.text = it }
                                    else -> vaultMgr.openPrivateRulesEditorDialog(conn) { status.text = it }
                                }
                            }.setNegativeButton("Close", null).show()
                    }
                    else -> {
                        AlertDialog.Builder(this).setTitle("Encrypted Phone Vault Backup")
                            .setItems(arrayOf("Export encrypted backup", "Restore vault backup")) { _, bw ->
                                if (bw == 0) promptExportVault() else vaultImporter.launch(arrayOf("*/*"))
                            }.setNegativeButton("Cancel", null).show()
                    }
                }
            }
            .setNegativeButton("Close", null).show()
    }

    private fun openSecurityMenu() {
        vaultMgr.openSecurityDialog(
            hasPin = hasLockPin(),
            onPinChanged = { registerShakeSensorIfEnabled() },
            onParanoidChanged = {
                applyParanoidUiVisibility()
                registerShakeSensorIfEnabled()
                if (store.getBoolean("wipe_on_task_removed", false)) {
                    try { startService(Intent(this, PrivateWipeService::class.java)) } catch (_: Exception) {}
                }
            },
            onStatus = { status.text = it }
        )
    }

    private fun applyParanoidUiVisibility() {
        val paranoid = store.getBoolean("paranoid_mode", false)
        saveBtn.visibility = if (paranoid) View.GONE else View.VISIBLE
        savedBtn.visibility = if (paranoid) View.GONE else View.VISIBLE
    }

    private fun showSampleCharacters() {
        val items = characterPresets()
        val labels = items.map { it.first }.toTypedArray()
        AlertDialog.Builder(this).setTitle("Load original sample character")
            .setItems(labels) { _, which ->
                val list = personas(); val at = list.length()
                list.put(at, JSONObject(items[which].second.toString()))
                savePersonasArray(list)
                refreshPersonas(at); renderThumbBar(); renderChips()
                status.text = "Loaded ${labels[which].substringBefore(" (")}."
                if (!sessionActive && transcript.childCount == 0 && !isStreaming) openScene()
            }.setNegativeButton("Cancel", null).show()
    }

    private fun promptPersonaImportExport() {
        val opts = arrayOf(
            "Import persona (.json / .docx / .txt)",
            "Import & REPLACE the current persona (keeps her pics)",
            "🌐 Import persona + pics (Babepedia etc.)",
            "Export current persona (.json)"
        )
        AlertDialog.Builder(this).setTitle("Persona files")
            .setItems(opts) { _, w ->
                when (w) {
                    0 -> personaImporter.launch(arrayOf("*/*"))
                    1 -> {
                        if (personas().length() == 0) { status.text = "No persona to replace."; return@setItems }
                        personaReplacer.launch(arrayOf("*/*"))
                    }
                    2 -> PrivateUrlImporter.openImportDialog(
                        this, api,
                        modeTitle = "Import free persona bio + pics",
                        onStatus = { status.text = it }
                    ) { parsedObj, paths ->
                        val list = personas(); val firstAt = list.length()
                        list.put(parsedObj)
                        savePersonasArray(list); refreshPersonas(firstAt); renderThumbBar(); renderChips()
                        val nm = parsedObj.optString("name", "Imported")
                        status.text = "Imported $nm" + if (paths.isNotEmpty()) " + ${paths.size} photo(s)." else "."
                    }
                    else -> exportPersona(selected())
                }
            }.show()
    }

    private fun showDropInStarters() {
        val starters = arrayOf(
            "Rainy booth \u2014 late-night cocktail bar",
            "Empty penthouse \u2014 city lights & skyline",
            "Stuck together \u2014 cabin with storm outside",
            "After hours \u2014 quiet office lock-in"
        )
        AlertDialog.Builder(this).setTitle("Drop-in starter (begins immediately)")
            .setItems(starters) { _, which ->
                val cur = currentPersona() ?: mkPreset("Elena", "25", "dark", "olive", "hazel", "black slip", "Lounge", "banter", "", "Flirty")
                val list = personas(); val idx = selected().coerceAtLeast(0)
                val updated = JSONObject(cur.toString()).put("scenario", starters[which])
                if (idx in 0 until list.length()) { list.put(idx, updated); savePersonasArray(list); refreshPersonas(idx) }
                openScene(force = true)
            }.setNegativeButton("Cancel", null).show()
    }

    private fun importPersona(uri: Uri, replaceCurrent: Boolean = false) {
        Thread {
            val bytes = try { contentResolver.openInputStream(uri)?.use { it.readBytes() } } catch (_: Exception) { null }
            if (bytes == null || bytes.isEmpty()) { runOnUiThread { status.text = "Couldn't read file." }; return@Thread }
            var text = ""
            try {
                if (bytes.size > 3 && bytes[0] == 0x50.toByte() && bytes[1] == 0x4B.toByte()) {
                    // A persona pack: zip with persona.json + images. Images are
                    // copied into vault storage and the JSON paths rewritten.
                    val nameToPath = HashMap<String, String>()
                    val mediaDir = PrivateMediaHelper.ensureNoMedia(this)
                    java.util.zip.ZipInputStream(bytes.inputStream()).use { zin ->
                        while (true) {
                            val entry = zin.nextEntry ?: break
                            val nm = entry.name.substringAfterLast('/')
                            when {
                                entry.isDirectory -> {}
                                nm.equals("persona.json", true) || (nm.endsWith(".json", true) && text.isEmpty()) ->
                                    text = zin.readBytes().toString(Charsets.UTF_8)
                                PrivateMediaHelper.extensionFromMimeAndName("", nm).isNotEmpty() -> {
                                    val ext = PrivateMediaHelper.extensionFromMimeAndName("", nm)
                                    if (ext.isNotEmpty() && !PrivateMediaHelper.isVideoPath(nm)) {
                                        val out = File(mediaDir, "pack_${System.currentTimeMillis()}_${(0..9999).random()}.$ext")
                                        try { out.writeBytes(zin.readBytes()); nameToPath[nm] = out.absolutePath } catch (_: Exception) {}
                                    }
                                }
                            }
                        }
                    }
                    if (text.isEmpty()) text = docxText(bytes)
                    if (nameToPath.isNotEmpty()) {
                        try {
                            val arr = personasFromText(text)
                            for (i in 0 until arr.length()) {
                                val p = arr.getJSONObject(i)
                                val mapped = JSONArray()
                                p.optJSONArray("pics")?.let { a ->
                                    for (j in 0 until a.length()) nameToPath[a.optString(j)]?.let(mapped::put)
                                }
                                if (mapped.length() > 0) {
                                    p.put("pics", mapped)
                                    if (p.optString("picture").isEmpty()) p.put("picture", mapped.optString(0))
                                }
                                nameToPath[p.optString("picture")]?.let { p.put("picture", it) }
                            }
                            text = arr.toString()
                        } catch (_: Exception) {}
                    }
                } else {
                    text = bytes.toString(Charsets.UTF_8)
                }
            } catch (_: Exception) { "" }
            val parsed = try { personasFromText(text) } catch (_: Exception) { JSONArray() }
            runOnUiThread {
                if (parsed.length() == 0) { status.text = "Couldn't parse persona from file."; return@runOnUiThread }
                val list = personas()
                if (replaceCurrent) {
                    val at = selected()
                    if (at !in 0 until list.length()) { status.text = "Pick a persona first."; return@runOnUiThread }
                    val old = list.getJSONObject(at)
                    val incoming = parsed.getJSONObject(0)
                    // Keep her saved media; the file only adds to it.
                    val keepPics = JSONArray()
                    old.optJSONArray("pics")?.let { a -> for (i in 0 until a.length()) keepPics.put(a.optString(i)) }
                    incoming.optJSONArray("pics")?.let { a ->
                        for (i in 0 until a.length()) {
                            val path = a.optString(i)
                            var dup = false
                            for (k in 0 until keepPics.length()) if (keepPics.optString(k) == path) dup = true
                            if (!dup) keepPics.put(path)
                        }
                    }
                    incoming.put("pics", keepPics)
                    incoming.put("picture", old.optString("picture").ifEmpty { incoming.optString("picture") })
                    list.put(at, incoming)
                    savePersonasArray(list); refreshPersonas(at); renderThumbBar(); renderChips()
                    status.text = "Replaced ${incoming.optString("name")} — her saved pics kept."
                } else {
                    val firstAt = list.length()
                    for (i in 0 until parsed.length()) list.put(parsed.getJSONObject(i))
                    savePersonasArray(list); refreshPersonas(firstAt); renderThumbBar(); renderChips()
                    status.text = "Imported ${parsed.length()} persona(s)."
                }
            }
        }.start()
    }

    private fun docxText(bytes: ByteArray): String = try {
        var doc = ""
        ZipInputStream(bytes.inputStream()).use { z ->
            while (true) {
                val e = z.nextEntry ?: break
                if (e.name == "word/document.xml") {
                    doc = z.bufferedReader().readText()
                        .replace(Regex("<w:br[^>]*/?>"), "\n")
                        .replace(Regex("<w:tab[^>]*/?>"), "\t")
                        .replace(Regex("</w:tc>"), "\t")
                        .replace(Regex("</w:p>"), "\n")
                        .replace(Regex("<[^>]+>"), "")
                        .replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
                        .replace("&quot;", "\"").replace("&apos;", "'")
                    break
                }
            }
        }
        doc
    } catch (_: Exception) { "" }

    private fun personasFromText(text: String): JSONArray = PrivatePersonaParser.parsePersonasJsonArray(text)

    private fun exportPersona(index: Int) {
        val list = personas()
        if (index !in 0 until list.length()) { status.text = "Pick a persona first."; return }
        val p = JSONObject(list.getJSONObject(index).toString())
        p.remove("picture"); p.remove("pics"); p.remove("backdrop_pic")
        p.optJSONObject("second")?.let { it.remove("picture"); it.remove("pics") }
        p.optJSONObject("third")?.let { it.remove("picture"); it.remove("pics") }
        pendingPersonaExport = p.toString(2)
        val base = p.optString("name").ifEmpty { "persona" }.replace(Regex("[^A-Za-z0-9_-]"), "_")
        personaExporter.launch("$base.json")
    }

    // ---------------------------------------------------------- Media & Aesthetics (#2, #43-46, #50)

    private fun ensureNoMedia() {
        PrivateMediaHelper.ensureNoMedia(this)
    }

    /** Hand bytes to the system file creator (used by the editor's album export). */
    fun exportDownload(name: String, bytes: ByteArray) {
        pendingExportBytes = bytes
        docExporter.launch(name)
    }

    private fun setAvatar(view: ImageView, path: String) {
        if (PrivateMediaHelper.bindImageOrGif(view, path, animate = true)) {
            view.visibility = View.VISIBLE
        } else {
            view.visibility = View.GONE
        }
    }

    private fun picsOf(persona: JSONObject): List<String> {
        val out = ArrayList<String>()
        persona.optJSONArray("pics")?.let { a -> for (i in 0 until a.length()) a.optString(i).takeIf { it.isNotEmpty() }?.let(out::add) }
        if (out.isEmpty()) persona.optString("picture").takeIf { it.isNotEmpty() }?.let(out::add)
        return out
    }

    private fun backdropAlpha(): Float = store.getFloat("backdrop_alpha", 0.22f).coerceIn(0f, 0.55f)

    private fun applyBackdropEffects() {
        if (::rootFrameRef.isInitialized) {
            if (store.getBoolean("amoled_black", false)) rootFrameRef.setBackgroundColor(Color.BLACK)
            else rootFrameRef.setBackgroundResource(R.drawable.bg_private)
        }
        if (::inlineStrip.isInitialized) {
            inlineStrip.visibility = if (store.getBoolean("inline_vault_strip", false)) View.VISIBLE else View.GONE
        }
        ambientVignette.visibility = if (store.getBoolean("backdrop_vignette", false)) View.VISIBLE else View.GONE
        val grav = store.getString("backdrop_gravity", "center")
        ambientBackdrop.scaleType = ImageView.ScaleType.CENTER_CROP
        if (grav == "top") {
            ambientBackdrop.pivotY = 0f
        }
        if (store.getBoolean("backdrop_motion", false) && ambientBackdrop.visibility == View.VISIBLE) {
            ambientBackdrop.animate().scaleX(1.06f).scaleY(1.06f).setDuration(14_000L).start()
        } else {
            ambientBackdrop.animate().cancel()
            ambientBackdrop.scaleX = 1f; ambientBackdrop.scaleY = 1f
        }
        val blur = store.getInt("backdrop_blur", 0).coerceIn(0, 24)
        if (Build.VERSION.SDK_INT >= 31) {
            ambientBackdrop.setRenderEffect(
                if (blur > 0) RenderEffect.createBlurEffect(blur.toFloat(), blur.toFloat(), Shader.TileMode.CLAMP) else null
            )
        }
    }

    private fun showAvatar(index: Int) {
        val list = personas()
        val cur = if (index in 0 until list.length()) list.getJSONObject(index) else JSONObject()
        setAvatar(avatar, cur.optString("picture"))
        setAvatar(avatar2, cur.optJSONObject("second")?.optString("picture") ?: "")
        setAvatar(avatar3, cur.optJSONObject("third")?.optString("picture") ?: "")
        val pics = picsOf(cur).filter { it.isNotEmpty() && File(it).exists() }
        val customBackdrop = cur.optString("backdrop_pic", "").takeIf { it.isNotEmpty() && File(it).exists() } ?: ""
        val cycleEvery = store.getInt("backdrop_cycle_turns", 0)
        val nonVideoPics = pics.filter { !PrivateMediaHelper.isVideoPath(it) }
        val chosenBackdrop = when {
            cycleEvery > 0 && nonVideoPics.size > 1 -> nonVideoPics[backdropCycleIdx % nonVideoPics.size]
            else -> PrivateMediaHelper.preferredBackdropPath(pics, customBackdrop)
        }
        val bAlpha = backdropAlpha()
        if (chosenBackdrop != null && bAlpha > 0.01f && PrivateMediaHelper.bindImageOrGif(ambientBackdrop, chosenBackdrop, animate = true)) {
            ambientBackdrop.alpha = bAlpha
            ambientBackdrop.visibility = View.VISIBLE
        } else {
            PrivateMediaHelper.stopImageAnimation(ambientBackdrop)
            ambientBackdrop.setImageDrawable(null); ambientBackdrop.visibility = View.GONE
        }
        personaName.text = cur.optString("name")
        applyAccent(cur, pulse = false)
        val sec = cur.optJSONObject("second")
        val th = cur.optJSONObject("third")
        avatar.setOnClickListener { galleryOverlay.openOrToggle(picsOf(cur), 1) }
        avatar2.setOnClickListener { galleryOverlay.openOrToggle(picsOf(sec ?: JSONObject()), 2) }
        avatar3.setOnClickListener { galleryOverlay.openOrToggle(picsOf(th ?: JSONObject()), 3) }
    }

    private fun pinCurrentGalleryBackdrop() {
        val path = galleryOverlay.currentPath() ?: return
        if (PrivateMediaHelper.isVideoPath(path)) {
            status.text = "Clips play in gallery — pick a photo or GIF for room backdrop."
            return
        }
        val list = personas(); val idx = selected()
        if (idx !in 0 until list.length()) return
        val p = list.getJSONObject(idx).put("backdrop_pic", path)
        list.put(idx, p); savePersonasArray(list)
        if (backdropAlpha() <= 0.01f) store.edit().putFloat("backdrop_alpha", 0.22f).apply()
        showAvatar(idx); status.text = "Pinned photo as room backdrop."
    }

    // ---------------------------------------------------------- Colors, Cross-Fade & Tension (#2, #3)

    private val traitColors = mapOf(
        "Flirty" to 0xFFFF5FA0.toInt(), "Romantic" to 0xFFFF7A9C.toInt(), "Dominant" to 0xFFFF4D5E.toInt(),
        "Submissive" to 0xFF6FA8FF.toInt(), "Playful" to 0xFF35E0D0.toInt(), "Dark & intense" to 0xFF8B5CFF.toInt(),
        "Sweet & caring" to 0xFFFFC06B.toInt(), "Custom" to 0xFF9AA6C8.toInt()
    )
    private val moodColors = mapOf(
        "playful" to 0xFF35E0D0.toInt(), "warm" to 0xFFFFC06B.toInt(), "tender" to 0xFFFF9BB3.toInt(),
        "teasing" to 0xFFFF5FA0.toInt(), "coy" to 0xFFB388FF.toInt(), "needy" to 0xFFFF6B9D.toInt(),
        "clingy" to 0xFFFF85A2.toInt(), "turned-on" to 0xFFFF3D7F.toInt(), "breathless" to 0xFFFF4D6D.toInt(),
        "bold" to 0xFFFF5252.toInt(), "dominant" to 0xFFE53935.toInt(), "intense" to 0xFF8B5CFF.toInt(),
        "submissive" to 0xFF6FA8FF.toInt(),
        "sharp" to 0xFF00E5FF.toInt(), "cool" to 0xFF64B5F6.toInt(), "bright" to 0xFFFFD54F.toInt(),
        "hard" to 0xFFEF5350.toInt(), "soft" to 0xFFF48FB1.toInt(), "light" to 0xFF80CBC4.toInt(),
        "candid" to 0xFF81C784.toInt(), "stoic" to 0xFF90A4AE.toInt(), "witty" to 0xFF4DD0E1.toInt(),
        "stubborn" to 0xFFFF8A65.toInt(), "generous" to 0xFFA5D6A7.toInt(), "cautious" to 0xFFB0BEC5.toInt(),
        "charming" to 0xFFFF80AB.toInt(), "restless" to 0xFFFFB74D.toInt(),
        "psychotic" to 0xFFFF1744.toInt(), "manipulative" to 0xFFAA00FF.toInt()
    )
    private val ambientColors = mapOf(
        "midnight" to 0xFF0A1428.toInt(), "amber" to 0xFF2B180A.toInt(), "violet" to 0xFF1D1030.toInt(),
        "rose" to 0xFF2B1020.toInt(), "crimson" to 0xFF2C0B12.toInt(), "emerald" to 0xFF0A241E.toInt()
    )

    private fun dpF(v: Float): Float = v * resources.displayMetrics.density
    private fun blendColor(c1: Int, c2: Int, ratio: Float): Int {
        val t = ratio.coerceIn(0f, 1f)
        return Color.rgb(
            (Color.red(c1) * (1f - t) + Color.red(c2) * t).toInt(),
            (Color.green(c1) * (1f - t) + Color.green(c2) * t).toInt(),
            (Color.blue(c1) * (1f - t) + Color.blue(c2) * t).toInt()
        )
    }

    private fun personaAccent(persona: JSONObject, avoidColors: List<Int> = emptyList(), slotIdx: Int = 1): Int {
        val hex = persona.optString("card_color", "").trim()
        if (hex.startsWith("#") && (hex.length == 7 || hex.length == 9)) {
            try { return Color.parseColor(hex) } catch (_: Exception) {}
        }
        val cols = persona.optString("preset", "").split(",").map { it.trim() }.filter { it.isNotEmpty() }.mapNotNull { traitColors[it] }
        if (cols.isNotEmpty()) {
            return Color.rgb(cols.sumOf { Color.red(it) } / cols.size, cols.sumOf { Color.green(it) } / cols.size, cols.sumOf { Color.blue(it) } / cols.size)
        }
        return PrivateBubbleFormatter.autoColorForName(persona.optCleanString("name", ""), slotIdx, avoidColors)
    }

    private fun effectiveAccent(persona: JSONObject): Int {
        val base = personaAccent(persona)
        val m = currentTactic.ifEmpty { currentMood }.trim().lowercase()
        val mc = moodColors[m] ?: moodColors.entries.firstOrNull { m.contains(it.key) }?.value ?: return base
        return blendColor(base, mc, 0.42f)
    }

    private fun darken(c: Int, f: Float): Int = Color.rgb((Color.red(c) * f).toInt(), (Color.green(c) * f).toInt(), (Color.blue(c) * f).toInt())

    private fun toggleChrome(collapsed: Boolean = !chromeCollapsed) {
        chromeCollapsed = collapsed
        chromePanel.visibility = if (collapsed) View.GONE else View.VISIBLE
        collapseBtn.text = if (collapsed) "\u25bc" else "\u25b2"
    }

    private fun updateAmbientScrim(accent: Int) {
        val amb = ambientColors[currentAmbient.lowercase()] ?: blendColor(0xFF060914.toInt(), accent, 0.14f)
        val topTarget = Color.argb(218, Color.red(amb), Color.green(amb), Color.blue(amb))
        val midC = blendColor(0xFF05070E.toInt(), amb, 0.45f)
        val midTarget = Color.argb(236, Color.red(midC), Color.green(midC), Color.blue(midC))
        val topStart = currentScrimTop
        val midStart = currentScrimMid
        currentScrimTop = topTarget; currentScrimMid = midTarget
        val ev = ArgbEvaluator()
        ValueAnimator.ofFloat(0f, 1f).setDuration(420L).apply {
            addUpdateListener { va ->
                val f = va.animatedValue as Float
                val t = ev.evaluate(f, topStart, topTarget) as Int
                val m = ev.evaluate(f, midStart, midTarget) as Int
                ambientScrim.background = GradientDrawable(GradientDrawable.Orientation.TOP_BOTTOM, intArrayOf(t, m, 0xF505070E.toInt()))
            }
            start()
        }
    }

    private fun applyAccent(cur: JSONObject, pulse: Boolean = false) {
        val accent = effectiveAccent(cur)
        val sec = cur.optJSONObject("second")
        avatar.background = GradientDrawable().apply { shape = GradientDrawable.OVAL; setColor(getColor(R.color.pv_surface)); setStroke(dpF(2f).toInt(), accent) }
        avatar2.background = GradientDrawable().apply { shape = GradientDrawable.OVAL; setColor(getColor(R.color.pv_surface)); setStroke(dpF(2f).toInt(), if (sec != null) personaAccent(sec) else accent) }
        avatar3.background = GradientDrawable().apply { shape = GradientDrawable.OVAL; setColor(getColor(R.color.pv_surface)); setStroke(dpF(2f).toInt(), 0xFFFFC06B.toInt()) }
        send.background = GradientDrawable(GradientDrawable.Orientation.TL_BR, intArrayOf(accent, darken(accent, 0.72f))).apply { shape = GradientDrawable.OVAL }
        input.background = GradientDrawable().apply { shape = GradientDrawable.RECTANGLE; cornerRadius = dpF(26f); setColor(getColor(R.color.pv_surface)); setStroke(dpF(1.6f).toInt(), accent) }
        personaName.setTextColor(accent)
        updateTensionBar(accent)
        updateAmbientScrim(accent)
        moodBadge.background = GradientDrawable().apply { cornerRadius = dpF(14f); setColor(blendColor(getColor(R.color.pv_surface), accent, 0.18f)); setStroke(dpF(1f).toInt(), blendColor(getColor(R.color.pv_line), accent, 0.72f)) }
        moodBadge.setTextColor(blendColor(getColor(R.color.pv_text), accent, 0.45f))
        if (pulse) {
            window.decorView.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
            moodBadge.animate().scaleX(1.06f).scaleY(1.06f).setDuration(180).withEndAction {
                moodBadge.animate().scaleX(1f).scaleY(1f).setDuration(180).start()
            }.start()
        }
    }

    private fun updateTensionBar(accent: Int) {
        val frac = when (currentTension.trim().lowercase()) { "rising" -> 0.50f; "high" -> 0.78f; "peak" -> 1.0f; else -> if (sessionActive) 0.24f else 0.12f }
        tensionFill.background = GradientDrawable(GradientDrawable.Orientation.LEFT_RIGHT, intArrayOf(accent, blendColor(accent, 0xFFFF3D7F.toInt(), if (currentTension.equals("peak", true)) 0.65f else 0.25f)))
        tensionTrack.post {
            val totalW = tensionTrack.width
            if (totalW <= 0) return@post
            val targetW = (totalW * frac).toInt().coerceAtLeast(12)
            val startW = tensionFill.layoutParams.width.coerceAtLeast(0)
            if (startW == targetW) return@post
            ValueAnimator.ofInt(startW, targetW).setDuration(380L).apply {
                addUpdateListener { va -> tensionFill.layoutParams = tensionFill.layoutParams.apply { width = va.animatedValue as Int } }
                start()
            }
        }
    }

    private fun updateMoodUi(mood: String, tension: String = "") {
        val cm = mood.trim(); val ct = tension.trim()
        val prevLabel = currentTactic.ifEmpty { currentMood }
        currentMood = cm; currentTension = ct
        val shown = currentTactic.ifEmpty { cm }.ifEmpty { "Bold" }
        val changed = shown.isNotEmpty() && !shown.equals(prevLabel, ignoreCase = true)
        moodBadge.text = if (ct.isNotEmpty()) "\u25cf $shown \u00b7 $ct \u25be" else "\u25cf $shown \u25be"
        moodBadge.visibility = View.VISIBLE
        applyAccent(currentPersona() ?: JSONObject(), pulse = changed)
    }

    private fun showTacticSwitchDialog() {
        val active = currentTactic.ifEmpty { currentMood }.ifEmpty { "Bold" }
        val labels = modelTactics.map { (name, desc) ->
            val mark = if (name.equals(active, ignoreCase = true)) "\u2713 " else ""
            "$mark$name \u2014 $desc"
        }.toTypedArray()
        AlertDialog.Builder(this)
            .setTitle("Switch model tactics")
            .setItems(labels) { _, which ->
                val (name, desc) = modelTactics[which]
                currentTactic = name
                updateMoodUi(name.lowercase(), currentTension)
                status.text = "Tactics: $name \u2014 $desc"
                Thread {
                    api.call(
                        "/private/tempo",
                        "POST",
                        JSONObject().put("tactic", name).put("tactic_note", desc).put("mood", name.lowercase())
                    )
                }.start()
            }
            .setNeutralButton("Auto mood") { _, _ ->
                currentTactic = ""
                updateMoodUi(currentMood, currentTension)
                status.text = "Tactics: Auto mood."
                Thread {
                    api.call("/private/tempo", "POST", JSONObject().put("tactic", "").put("tactic_note", ""))
                }.start()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    // ---------------------------------------------------------- Bubble Rendering & Typography (#3, #4, #7-17, #20, #22, #24, #66)

    private fun chosenTypeface(): Typeface = when (store.getString("font_family", "sans")) {
        "serif" -> Typeface.SERIF
        "mono" -> Typeface.MONOSPACE
        else -> Typeface.SANS_SERIF
    }

    private fun bubbleDrawableFor(mine: Boolean, isTail: Boolean, speakerCol: Int?): GradientDrawable {
        val rBig = dpF(16f); val rTail = dpF(5f)
        val radii = if (mine) {
            floatArrayOf(rBig, rBig, rBig, rBig, if (isTail) rTail else rBig, if (isTail) rTail else rBig, rBig, rBig)
        } else {
            floatArrayOf(rBig, rBig, rBig, rBig, rBig, rBig, if (isTail) rTail else rBig, if (isTail) rTail else rBig)
        }
        val baseFill = getColor(if (mine) R.color.pv_bubble_user else R.color.pv_surface)
        val fill = if (!mine && speakerCol != null) blendColor(baseFill, speakerCol, 0.24f) else baseFill
        val strokeCol = if (!mine && speakerCol != null) Color.argb(215, Color.red(speakerCol), Color.green(speakerCol), Color.blue(speakerCol)) else getColor(R.color.pv_line)
        return GradientDrawable().apply {
            cornerRadii = radii
            setColor(fill)
            setStroke(dpF(if (speakerCol != null) 1.6f else 1f).toInt(), strokeCol)
        }
    }

    private fun speakerPairsFor(cur: JSONObject): List<Pair<String, Int>> {
        val out = ArrayList<Pair<String, Int>>()
        val n1 = cur.optCleanString("name", "").trim()
        val c1 = effectiveAccent(cur)
        if (n1.isNotEmpty()) out.add(n1 to c1)
        val usedCols = mutableListOf(c1)
        cur.optJSONObject("second")?.let { sec ->
            val n2 = sec.optCleanString("name", "").trim()
            if (n2.isNotEmpty()) {
                val c2 = personaAccent(sec, usedCols, slotIdx = 2)
                usedCols.add(c2)
                out.add(n2 to c2)
            }
        }
        cur.optJSONObject("third")?.let { th ->
            val n3 = th.optCleanString("name", "").trim()
            if (n3.isNotEmpty()) {
                val c3 = personaAccent(th, usedCols, slotIdx = 3)
                out.add(n3 to c3)
            }
        }
        return out
    }

    private fun resolveSpeakerColor(meta: BubbleMeta, pairs: List<Pair<String, Int>>): Int? {
        if (meta.isUser || pairs.isEmpty()) return null
        if (meta.speakerIdx in 1..pairs.size) return pairs[meta.speakerIdx - 1].second
        val nm = meta.speakerName.trim()
        if (nm.isNotEmpty()) {
            pairs.firstOrNull { it.first.equals(nm, ignoreCase = true) }?.let { return it.second }
            return PrivateBubbleFormatter.autoColorForName(nm)
        }
        val detected = if (pairs.size >= 2) PrivateBubbleFormatter.detectPrimarySpeakerIndex(meta.displayText, pairs.map { it.first }) else 1
        return if (detected in 1..pairs.size) pairs[detected - 1].second else pairs.first().second
    }

    private fun formatStoryText(raw: String): CharSequence {
        val cur = currentPersona() ?: JSONObject()
        val accent = effectiveAccent(cur)
        val actionColor = blendColor(getColor(R.color.pv_text_dim), accent, 0.28f)
        val dialogueColor = 0xFFF7FAFF.toInt()
        val speakers = speakerPairsFor(cur)
        return PrivateBubbleFormatter.formatStorySpan(
            raw, actionColor, dialogueColor, speakers,
            smartTypography = store.getBoolean("smart_typography", true),
            searchQuery = activeSearchQuery,
            extraBannedCsv = store.getString("custom_banned_words", "").orEmpty()
        )
    }

    private fun renderBubbleText(tv: TextView, meta: BubbleMeta) {
        val cur = currentPersona() ?: JSONObject()
        val pairs = speakerPairsFor(cur)
        val spLabel = meta.speakerName.ifEmpty {
            if (meta.speakerIdx in 1..pairs.size) pairs[meta.speakerIdx - 1].first
            else cur.optCleanString("name").orEmpty().ifEmpty { "HER" }
        }
        val (extractedRaw, _) = if (!meta.isUser) PrivateBubbleFormatter.extractTwoPaths(meta.displayText) else meta.displayText to null
        val displayRaw = if (!meta.isUser) PrivateBubbleFormatter.stripLeadingSpeakerTag(extractedRaw, spLabel) else extractedRaw
        val formatted = if (!meta.isUser && displayRaw.isNotEmpty()) formatStoryText(displayRaw) else displayRaw
        val layoutMode = store.getString("reading_layout", "bubble")
        if (meta.turnIndex >= 0 && !meta.isUser) {
            val spCol = resolveSpeakerColor(meta, pairs) ?: getColor(R.color.pv_accent)
            val spTag = if (layoutMode == "script") "${spLabel.uppercase()}:\n" else "${spLabel}\n"
            val tail = if (meta.showTimestamp) "\n#${meta.turnIndex + 1} · \u23f1 ${PrivateBubbleFormatter.relativeTimeLabel(meta.createdAtMs)}" else ""
            val sb = android.text.SpannableStringBuilder(spTag).apply {
                setSpan(android.text.style.ForegroundColorSpan(spCol), 0, spTag.length, android.text.Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                setSpan(android.text.style.StyleSpan(Typeface.BOLD), 0, spTag.length, android.text.Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                setSpan(android.text.style.RelativeSizeSpan(0.84f), 0, spTag.length, android.text.Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                append(formatted)
                if (tail.isNotEmpty()) {
                    val s = length
                    append(tail)
                    setSpan(android.text.style.ForegroundColorSpan(getColor(R.color.pv_text_dim)), s, length, android.text.Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                    setSpan(android.text.style.RelativeSizeSpan(0.72f), s, length, android.text.Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                }
            }
            tv.text = sb
        } else if (meta.showTimestamp && meta.createdAtMs > 0L) {
            tv.text = "${formatted}\n\u23f1 ${PrivateBubbleFormatter.relativeTimeLabel(meta.createdAtMs)}"
        } else {
            tv.text = formatted
        }
    }

    private fun rerenderTranscriptFormatting() {
        val sz = store.getInt("font_size_sp", 16).toFloat()
        val tf = chosenTypeface()
        val compact = store.getBoolean("compact_bubbles", false)
        val ph = dpF(if (compact) 11f else 15f).toInt()
        val pv = dpF(if (compact) 8f else 12f).toInt()
        val cur = currentPersona() ?: JSONObject()
        val pairs = speakerPairsFor(cur)
        for (i in 0 until transcript.childCount) {
            val v = transcript.getChildAt(i) as? TextView ?: continue
            val meta = v.tag as? BubbleMeta ?: continue
            if (meta.rawText.startsWith("[Stage:") || meta.rawText.startsWith("\u2500\u2500")) continue
            v.typeface = tf
            v.textSize = sz
            v.setPadding(ph, pv, ph, pv)
            if (!meta.isUser && !meta.rawText.startsWith("[Scenario") && pairs.isNotEmpty()) {
                val tint = resolveSpeakerColor(meta, pairs)
                v.background = bubbleDrawableFor(false, v == lastBotBubble, tint)
            }
            renderBubbleText(v, meta)
        }
    }

    private fun addChapterDividerIfStage(userText: String) {
        val divLabel = PrivateBubbleFormatter.chapterLabelFromStageNote(userText) ?: return
        val dv = TextView(this).apply {
            text = divLabel; textSize = 11f; gravity = Gravity.CENTER
            setTextColor(getColor(R.color.pv_accent))
            setPadding(0, dpF(10f).toInt(), 0, dpF(4f).toInt())
        }
        transcript.addView(dv, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT))
    }

    private fun addBubble(text: String, mine: Boolean) { addBubbleView(text, mine) }

    private fun addBubbleView(
        text: String,
        mine: Boolean,
        turnIndex: Int = -1,
        stageNote: Boolean = false,
        rawTurnText: String = text,
        speakerIdx: Int = 0,
        speakerName: String = "",
        createdAtMs: Long = System.currentTimeMillis(),
        insertAt: Int = -1,
        animateEntry: Boolean = true
    ): TextView {
        if (mine && stageNote) addChapterDividerIfStage(text)
        val den = resources.displayMetrics.density
        val compact = store.getBoolean("compact_bubbles", false)
        val fontSp = store.getInt("font_size_sp", 16).toFloat()
        val meta = BubbleMeta(
            turnIndex = turnIndex,
            isUser = mine,
            rawText = rawTurnText,
            createdAtMs = createdAtMs,
            displayText = text,
            speakerIdx = speakerIdx,
            speakerName = speakerName
        )
        val cur = currentPersona() ?: JSONObject()
        val pairs = speakerPairsFor(cur)
        val speakerCol = if (!mine && !stageNote) resolveSpeakerColor(meta, pairs) else null

        val tv = TextView(this).apply {
            textSize = if (stageNote) 13f else fontSp
            typeface = if (stageNote) Typeface.create(chosenTypeface(), Typeface.ITALIC) else chosenTypeface()
            setTextColor(getColor(if (stageNote) R.color.pv_text_dim else R.color.pv_text))
            setLineSpacing(0f, 1.15f)
            maxWidth = (resources.displayMetrics.widthPixels * 0.84).toInt()
            if (stageNote) setBackgroundResource(R.drawable.bg_pill_p) else background = bubbleDrawableFor(mine, true, speakerCol)
            val ph = (if (compact) 11f else 15f) * den
            val pv = (if (stageNote) 8f else if (compact) 8f else 12f) * den
            setPadding(ph.toInt(), pv.toInt(), ph.toInt(), pv.toInt())
        }
        tv.tag = meta
        renderBubbleText(tv, meta)

        if (turnIndex >= 0) {
            tv.setOnLongClickListener { showBranchDialog(tv); true }
            if (!mine && !stageNote) {
                var lastTap = 0L
                val swipeLeft = GestureDetector(this, object : GestureDetector.SimpleOnGestureListener() {
                    override fun onFling(e1: MotionEvent?, e2: MotionEvent, vx: Float, vy: Float): Boolean {
                        if (e1 != null && (e1.x - e2.x) > 110f && abs(vx) > 220f && tv == lastBotBubble && !isStreaming) {
                            window.decorView.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
                            reroll(null)
                            return true
                        }
                        return false
                    }
                })
                tv.setOnTouchListener { _, ev -> swipeLeft.onTouchEvent(ev); false }
                tv.setOnClickListener {
                    val now = System.currentTimeMillis()
                    if (now - lastTap in 1..320 && tv == lastBotBubble && !isStreaming) {
                        continueReply()
                        lastTap = 0L
                    } else {
                        lastTap = now
                        meta.showTimestamp = !meta.showTimestamp
                        renderBubbleText(tv, meta)
                    }
                }
            } else if (mine && !stageNote) {
                tv.setOnClickListener {
                    meta.showTimestamp = !meta.showTimestamp
                    renderBubbleText(tv, meta)
                }
            }
        }
        val layoutMode = store.getString("reading_layout", "bubble")
        val lp = LinearLayout.LayoutParams(
            if (layoutMode == "journal") ViewGroup.LayoutParams.MATCH_PARENT else ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT
        ).apply {
            gravity = if (stageNote) Gravity.CENTER_HORIZONTAL else if (layoutMode == "journal") Gravity.CENTER_HORIZONTAL else if (mine) Gravity.END else Gravity.START
            topMargin = ((if (compact) 5f else 8f) * den).toInt()
        }
        if (insertAt in 0..transcript.childCount) transcript.addView(tv, insertAt, lp) else transcript.addView(tv, lp)
        if (mine && !stageNote && turnIndex >= 0) {
            // Subtle single-tap Edit pill under your latest bubble (#24)
            updateQuickEditLink(turnIndex, text)
        }
        if (animateEntry) {
            tv.alpha = 0f; tv.translationY = 16f * den
            tv.animate().alpha(1f).translationY(0f).setDuration(220).start()
        } else {
            tv.alpha = 1f; tv.translationY = 0f
        }
        scrollToBottomIfUnlocked()
        return tv
    }

    private fun renderBotTurnBubbles(
        turnIndex: Int,
        rawTurnText: String,
        replacingBubble: TextView? = null,
        createdAtMs: Long = System.currentTimeMillis(),
        animateEntry: Boolean = true
    ): TextView {
        val cur = currentPersona() ?: JSONObject()
        val pairs = speakerPairsFor(cur)
        val (cleanBody, _) = PrivateBubbleFormatter.extractTwoPaths(rawTurnText)
        val segs = if (pairs.size >= 2) {
            PrivateBubbleFormatter.splitSpeakerSegments(cleanBody, pairs.map { it.first })
        } else {
            emptyList()
        }

        var insertPos = -1
        if (replacingBubble != null) {
            if (turnIndex >= 0) {
                for (i in transcript.childCount - 1 downTo 0) {
                    val child = transcript.getChildAt(i)
                    val bm = (child as? TextView)?.tag as? BubbleMeta
                    val matchSameTurn = bm != null && !bm.isUser && bm.turnIndex == turnIndex
                    if (matchSameTurn || child == replacingBubble) {
                        insertPos = i
                        transcript.removeViewAt(i)
                    }
                }
            } else {
                val idx = transcript.indexOfChild(replacingBubble)
                if (idx >= 0) {
                    insertPos = idx
                    transcript.removeViewAt(idx)
                }
            }
        }

        if (segs.size >= 2) {
            var lastCreated: TextView? = null
            segs.forEachIndexed { offset, seg ->
                val at = if (insertPos >= 0) insertPos + offset else -1
                lastCreated = addBubbleView(
                    text = seg.text,
                    mine = false,
                    turnIndex = turnIndex,
                    stageNote = false,
                    rawTurnText = rawTurnText,
                    speakerIdx = seg.speakerIndex,
                    speakerName = seg.speakerName,
                    createdAtMs = createdAtMs,
                    insertAt = at,
                    animateEntry = animateEntry
                )
            }
            return lastCreated!!
        }

        val fallbackFirst = pairs.firstOrNull()
        val spIdx = segs.firstOrNull()?.speakerIndex?.takeIf { it > 0 } ?: if (fallbackFirst != null) 1 else 0
        val spName = segs.firstOrNull()?.speakerName?.ifEmpty { fallbackFirst?.first.orEmpty() } ?: fallbackFirst?.first.orEmpty()
        return addBubbleView(
            text = rawTurnText,
            mine = false,
            turnIndex = turnIndex,
            stageNote = false,
            rawTurnText = rawTurnText,
            speakerIdx = spIdx,
            speakerName = spName,
            createdAtMs = createdAtMs,
            insertAt = insertPos,
            animateEntry = animateEntry
        )
    }

    private fun updateQuickEditLink(turnIndex: Int, rawText: String) {
        // Long-press still gives full branch menu; single-tap on Edit badge updates your last line immediately.
        for (i in transcript.childCount - 1 downTo 0) {
            val v = transcript.getChildAt(i)
            if (v.tag == "quick_edit_pill") transcript.removeViewAt(i)
        }
        val editPill = TextView(this).apply {
            tag = "quick_edit_pill"
            text = "\u270e Edit"; textSize = 10f; setTextColor(getColor(R.color.pv_text_dim))
            setPadding(dpF(6f).toInt(), dpF(2f).toInt(), dpF(6f).toInt(), dpF(2f).toInt())
            setOnClickListener {
                if (isStreaming) return@setOnClickListener
                val et = EditText(this@PrivateChatActivity).apply { setText(rawText); setSelection(rawText.length) }
                AlertDialog.Builder(this@PrivateChatActivity).setTitle("Edit & branch")
                    .setView(et)
                    .setPositiveButton("Send") { _, _ ->
                        val nt = et.text.toString().trim()
                        if (nt.isNotEmpty()) rewindTo(turnIndex) { sendMessageText(nt) }
                    }
                    .setNegativeButton("Cancel", null).show()
            }
        }
        val elp = LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { gravity = Gravity.END }
        transcript.addView(editPill, elp)
    }

    private fun scrollToBottomNow() {
        isProgrammaticScroll = true
        val targetY = (transcript.bottom + scroll.paddingBottom - scroll.height).coerceAtLeast(0)
        scroll.scrollTo(0, targetY)
        scroll.post {
            val settledY = (transcript.bottom + scroll.paddingBottom - scroll.height).coerceAtLeast(0)
            if (scroll.scrollY < settledY) scroll.scrollTo(0, settledY)
            isProgrammaticScroll = false
        }
    }

    private fun scrollToBottomIfUnlocked() {
        if (!autoScrollLocked) scroll.post {
            if (!autoScrollLocked) scrollToBottomNow()
        }
    }

    private fun showTypingIndicatorOn(bubble: TextView) {
        typingAnimator?.cancel()
        typingBubble = bubble
        val frames = arrayOf("●  ○  ○", "○  ●  ○", "○  ○  ●")
        var idx = 0
        typingAnimator = ValueAnimator.ofInt(0, 3).apply {
            duration = 900L; repeatCount = ValueAnimator.INFINITE
            addUpdateListener {
                if (typingBubble == bubble && bubble.tag !is String) {
                    idx = (idx + 1) % frames.size
                    bubble.text = frames[idx]
                }
            }
            start()
        }
    }

    private fun stopTypingIndicator() {
        typingAnimator?.cancel(); typingAnimator = null; typingBubble = null
    }

    private fun startTitleShimmer(active: Boolean) {
        shimmerAnimator?.cancel(); shimmerAnimator = null
        if (!active) { personaName.alpha = 1f; return }
        shimmerAnimator = ValueAnimator.ofFloat(0.65f, 1f).apply {
            duration = 650L; repeatMode = ValueAnimator.REVERSE; repeatCount = ValueAnimator.INFINITE
            addUpdateListener { personaName.alpha = it.animatedValue as Float }
            start()
        }
    }

    // ---------------------------------------------------------- Story Helpers & Streaming (#11, #18, #80, #92, #94)

    private fun styleFor(presetStr: String): String =
        presetStr.split(",").map { it.trim() }.filter { it.isNotEmpty() }
            .mapNotNull { presets[it] }.filter { it.isNotEmpty() }.joinToString(".  She is also ")

    private fun buildPersona(p: JSONObject): JSONObject {
        val persona = JSONObject(p.toString())
        persona.put("style", styleFor(p.optString("preset")))

        // Her own tone wins; the global mood is only a fallback when she has none.
        fun applyTactic(obj: JSONObject, slotLabel: String) {
            val own = obj.optCleanString("tactic", "").trim()
            val chosen = own.ifEmpty { currentTactic }
            if (chosen.isEmpty()) {
                obj.remove("tactic"); obj.remove("tactic_note")
                return
            }
            obj.put("tactic", chosen)
            val note = obj.optCleanString("tactic_note", "").trim().ifEmpty { PrivateTactics.note(chosen) }
            if (note.isNotEmpty()) obj.put("tactic_note", note) else obj.remove("tactic_note")
        }
        applyTactic(persona, "girl 1")
        if (persona.has("second")) {
            val sec = persona.optJSONObject("second") ?: JSONObject()
            sec.put("style", styleFor(sec.optString("preset")))
            applyTactic(sec, "girl 2")
            persona.put("second", sec)
        }
        if (persona.has("third")) {
            val th = persona.optJSONObject("third") ?: JSONObject()
            th.put("style", styleFor(th.optString("preset")))
            applyTactic(th, "girl 3")
            persona.put("third", th)
        }
        return persona
    }

    private fun currentPersona(): JSONObject? {
        val list = personas(); val idx = selected()
        return if (idx in 0 until list.length()) list.getJSONObject(idx) else null
    }

    private fun reroll(editedMsg: String?) {
        if (isStreaming) return
        val bubble = lastBotBubble ?: run { status.text = "Nothing to re-roll yet."; return }
        val p = currentPersona() ?: return
        val prevReply = (bubble.tag as? BubbleMeta)?.rawText ?: bubble.text.toString()
        val body = JSONObject().put("persona", buildPersona(p)).put("unfiltered", p.optBoolean("unfiltered"))
        if (editedMsg != null) body.put("message", editedMsg)
        bubble.text = ""
        status.text = "Re-rolling\u2026"
        streamReply("/private/reroll", body, bubble, "", onFinishedComparePrev = prevReply) {}
    }

    private fun continueReply() {
        if (isStreaming) return
        val bubble = lastBotBubble ?: run { status.text = "Nothing to continue yet."; return }
        val p = currentPersona() ?: return
        val base = (bubble.tag as? BubbleMeta)?.rawText ?: bubble.text.toString()
        val body = JSONObject().put("persona", buildPersona(p)).put("unfiltered", p.optBoolean("unfiltered"))
        status.text = "Continuing\u2026"
        streamReply("/private/continue", body, bubble, base) {}
    }

    private fun abortGeneration() {
        activeStreamControl?.cancel()
        Thread { api.call("/private/abort", "POST", null) }.start()
        status.text = "Stopping generation…"
    }

    private fun streamReply(
        path: String,
        body: JSONObject,
        bubble: TextView,
        base: String,
        onFinishedComparePrev: String? = null,
        onEmpty: () -> Unit
    ) {
        cancelIdleNudge()
        isStreaming = true
        send.text = "\u25a0" // Stop generating (#80)
        startTitleShimmer(true)
        if (base.isEmpty()) showTypingIndicatorOn(bubble)
        mainHandler.removeCallbacks(stopKeepAliveRunnable)
        val startedKeepAlive = api.hasServerConfig()
        if (startedKeepAlive) {
            ThinkingKeepAliveService.start(applicationContext)
        }
        val ctrl = PrivateApiClient.StreamControl()
        activeStreamControl = ctrl
        val acc = StringBuilder()
        var lastRenderAt = 0L
        val liveBubbles = mutableListOf(bubble)

        fun trimExtraLiveBubbles() {
            while (liveBubbles.size > 1) {
                val extra = liveBubbles.removeAt(liveBubbles.lastIndex)
                transcript.removeView(extra)
            }
        }

        val restoreSnapshot = if (pendingServerMirrorRestore && path != "/private/open/stream") {
            buildMirrorRestorePayload(maxTurnExclusive = currentTurnCount)
        } else null

        Thread {
            if (restoreSnapshot != null && (restoreSnapshot.optJSONArray("turns")?.length() ?: 0) > 0) {
                val synced = api.call("/private/restore_turns", "POST", restoreSnapshot)
                if (synced?.optBoolean("ok") == true) {
                    pendingServerMirrorRestore = false
                }
            }
            api.stream(
                path, body, ctrl,
                onDelta = { t ->
                    acc.append(t)
                    val now = System.currentTimeMillis()
                    if (now - lastRenderAt >= 85L || t.contains('*') || t == "\n\n") {
                        lastRenderAt = now
                        val txt = if (base.isEmpty()) acc.toString() else "$base $acc"
                        val waitingForNextGirl = (t == "\n\n" || txt.endsWith("\n\n"))
                        runOnUiThread {
                            if (isFinishing || isDestroyed) return@runOnUiThread
                            stopTypingIndicator()
                            val curP = currentPersona()
                            val pairs = if (curP != null) speakerPairsFor(curP) else emptyList()
                            if (pairs.size >= 2) {
                                val (cleanLive, _) = PrivateBubbleFormatter.extractTwoPaths(txt)
                                val segsBase = PrivateBubbleFormatter.splitSpeakerSegments(cleanLive, pairs.map { it.first })
                                val segsNow = if (waitingForNextGirl && segsBase.isNotEmpty() && segsBase.size < pairs.size) {
                                    val spokenLower = segsBase.map { it.speakerName.lowercase() }.toSet()
                                    val nextPairIdx = pairs.indexOfFirst { it.first.lowercase() !in spokenLower }
                                    if (nextPairIdx >= 0) {
                                        segsBase + PrivateBubbleFormatter.SpeakerSegment(
                                            speakerIndex = nextPairIdx + 1,
                                            speakerName = pairs[nextPairIdx].first,
                                            text = "${pairs[nextPairIdx].first}: Typing\u2026"
                                        )
                                    } else segsBase
                                } else segsBase
                                if (segsNow.isNotEmpty()) {
                                    val anchorPos = transcript.indexOfChild(liveBubbles[0])
                                    val baseMeta = liveBubbles[0].tag as? BubbleMeta
                                    val tIdx = baseMeta?.turnIndex ?: currentTurnCount
                                    val createdAt = baseMeta?.createdAtMs ?: System.currentTimeMillis()
                                    while (liveBubbles.size > segsNow.size) {
                                        val extra = liveBubbles.removeAt(liveBubbles.lastIndex)
                                        transcript.removeView(extra)
                                    }
                                    segsNow.forEachIndexed { idx, seg ->
                                        val tv = if (idx < liveBubbles.size) {
                                            liveBubbles[idx]
                                        } else {
                                            val insertIdx = if (anchorPos >= 0) (anchorPos + idx).coerceAtMost(transcript.childCount) else -1
                                            val added = addBubbleView(
                                                text = seg.text,
                                                mine = false,
                                                turnIndex = tIdx,
                                                stageNote = false,
                                                rawTurnText = txt,
                                                speakerIdx = seg.speakerIndex,
                                                speakerName = seg.speakerName,
                                                createdAtMs = createdAt,
                                                insertAt = insertIdx
                                            )
                                            liveBubbles.add(added)
                                            added
                                        }
                                        val prevMeta = tv.tag as? BubbleMeta
                                        val updMeta = (prevMeta ?: BubbleMeta(
                                            turnIndex = tIdx,
                                            isUser = false,
                                            rawText = txt,
                                            createdAtMs = createdAt,
                                            displayText = seg.text,
                                            speakerIdx = seg.speakerIndex,
                                            speakerName = seg.speakerName
                                        )).copy(
                                            rawText = txt,
                                            displayText = seg.text,
                                            speakerIdx = seg.speakerIndex,
                                            speakerName = seg.speakerName
                                        )
                                        tv.tag = updMeta
                                        val col = resolveSpeakerColor(updMeta, pairs)
                                        tv.background = bubbleDrawableFor(false, idx == segsNow.lastIndex, col)
                                        renderBubbleText(tv, updMeta)
                                    }
                                    val activeSp = segsNow.lastOrNull { it.speakerName.isNotEmpty() }?.speakerName
                                    if (!activeSp.isNullOrEmpty()) {
                                        status.text = if (waitingForNextGirl) "\u2728 $activeSp preparing\u2026" else "\u2728 $activeSp responding\u2026"
                                    }
                                } else {
                                    bubble.text = formatStoryText(txt)
                                }
                            } else {
                                bubble.text = formatStoryText(txt) // live streaming format (#11)
                            }
                            scrollToBottomIfUnlocked()
                        }
                    }
                },
                onMeta = { metaObj ->
                    runOnUiThread {
                        if (!isFinishing && !isDestroyed) {
                            applySessionMeta(metaObj)
                            refreshHudTextOnly()
                            val loadMsg = metaObj.optCleanString("loading_status").trim()
                            if (loadMsg.isNotEmpty()) {
                                status.text = loadMsg
                            }
                        }
                    }
                },
                onDone = { full, err, doneObj ->
                    runOnUiThread {
                        if (isFinishing || isDestroyed) return@runOnUiThread
                        stopTypingIndicator()
                        startTitleShimmer(false)
                        activeStreamControl = null
                        isStreaming = false
                        send.text = "\u27a4"
                        if (startedKeepAlive) {
                            // Wait briefly before stopService so Android 12+ startForeground finishes first
                            mainHandler.postDelayed(stopKeepAliveRunnable, 500L)
                        }
                        trimExtraLiveBubbles()
                        val wasCancelled = ctrl.cancelled.get()
                        val targetTurnIdx = (bubble.tag as? BubbleMeta)?.turnIndex ?: currentTurnCount
                        if (full.isNotEmpty()) {
                            val combined = if (base.isEmpty()) full else "$base $full"
                            val createdAt = (bubble.tag as? BubbleMeta)?.createdAtMs ?: System.currentTimeMillis()
                            val renderedLast = renderBotTurnBubbles(
                                turnIndex = targetTurnIdx,
                                rawTurnText = combined,
                                replacingBubble = bubble,
                                createdAtMs = createdAt
                            )
                            lastBotBubble = renderedLast
                            sessionActive = true
                            lastTtftMs = doneObj?.optInt("ttft_ms", 0) ?: 0
                            lastTokS = doneObj?.optDouble("tok_s", 0.0) ?: 0.0
                            if (doneObj != null) {
                                applySessionMeta(doneObj)
                                if (doneObj.optBoolean("state_pending", false)) {
                                    hudRefreshRetries = 0
                                    mainHandler.removeCallbacks(hudFollowupRunnable)
                                    mainHandler.postDelayed(hudFollowupRunnable, 1800L)
                                }
                            }
                            if ((doneObj == null || !doneObj.has("turns")) && base.isEmpty() && onFinishedComparePrev == null) {
                                currentTurnCount = maxOf(currentTurnCount, targetTurnIdx + 1)
                            }
                            renderTwoPathsChoices(combined)
                            if (store.getBoolean("auto_tts_enabled", false)) {
                                speakTurnBySpeaker(combined)
                            }
                            if (store.getBoolean("haptics_enabled", true)) {
                                val hKind = if (PrivateBubbleFormatter.isChapterMilestoneTurn(currentTurnCount)) HapticFeedbackConstants.LONG_PRESS else HapticFeedbackConstants.CLOCK_TICK
                                window.decorView.performHapticFeedback(hKind)
                            }
                            saveActiveSessionMirror()
                            autoCycleBackdropIfNeeded()
                            scrollToBottomIfUnlocked()
                            refreshHudTextOnly()
                            scheduleIdleNudge()
                            if (!onFinishedComparePrev.isNullOrEmpty() && onFinishedComparePrev != combined) {
                                offerCompareReroll(renderedLast, onFinishedComparePrev, combined)
                            }
                            if (!wasCancelled && (err != null || doneObj == null) && !pendingServerMirrorRestore) {
                                syncMissingTurnsFromServer(preferLastTurnUpdate = true)
                            }
                        } else if (wasCancelled || !api.hasServerConfig() || api.offlineStealthMode) {
                            onEmpty()
                            val cleanErr = err?.trim()?.takeIf { it.isNotEmpty() && !it.equals("null", ignoreCase = true) }
                            status.text = cleanErr ?: if (wasCancelled) "Stopped." else "Couldn't reach the desktop."
                        } else {
                            recoverTurnFromHistoryOrFail(
                                targetTurnIdx = targetTurnIdx,
                                base = base,
                                prevReply = onFinishedComparePrev,
                                bubble = bubble,
                                err = err,
                                onEmpty = onEmpty
                            )
                        }
                    }
                }
            )
        }.start()
    }

    private fun findBotBubbleForTurn(turnIndex: Int): TextView? {
        for (i in transcript.childCount - 1 downTo 0) {
            val tv = transcript.getChildAt(i) as? TextView ?: continue
            val bm = tv.tag as? BubbleMeta ?: continue
            if (!bm.isUser && bm.turnIndex == turnIndex) return tv
        }
        return null
    }

    private fun applyHistorySyncResult(r: JSONObject, preferLastTurnUpdate: Boolean) {
        if (r.optBoolean("active") != true) return
        val serverArr = r.optJSONArray("history") ?: return
        if (serverArr.length() == 0) return

        val localArr = extractTranscriptTurns()
        if (localArr.length() == 0) {
            populateTranscriptFromArray(serverArr)
            sessionActive = true
            openerAttemptedForSession = true
            queuedOfflineMsg = null
            queuedOfflineMsgId = null
            retryBar.visibility = View.GONE
            applySessionMeta(r)
            refreshHudTextOnly()
            updateStartModeUi()
            saveActiveSessionMirror()
            scheduleIdleNudge()
            return
        }
        if (serverArr.length() < localArr.length()) return
        for (i in 0 until localArr.length()) {
            val lu = localArr.optJSONObject(i)?.optCleanString("user").orEmpty().trim()
            val su = serverArr.optJSONObject(i)?.optCleanString("user").orEmpty().trim()
            if (lu != su) return
        }

        var changed = false
        val lastLocalIdx = localArr.length() - 1
        val localLastRep = localArr.optJSONObject(lastLocalIdx)?.optCleanString("reply").orEmpty().trim()
        val serverLastRep = serverArr.optJSONObject(lastLocalIdx)?.optCleanString("reply").orEmpty().trim()
        if (serverLastRep.isNotEmpty() && (localLastRep.isEmpty() || (preferLastTurnUpdate && serverLastRep != localLastRep))) {
            val existingBot = findBotBubbleForTurn(lastLocalIdx)
            lastBotBubble = renderBotTurnBubbles(lastLocalIdx, serverLastRep, replacingBubble = existingBot, animateEntry = false)
            changed = true
        }
        for (i in localArr.length() until serverArr.length()) {
            val item = serverArr.optJSONObject(i) ?: continue
            val u = item.optCleanString("user").trim()
            val rep = item.optCleanString("reply").trim()
            if (u.isNotEmpty()) {
                lastUserBubble = addBubbleView(u, true, i, u.startsWith("[Stage:"), animateEntry = false)
                lastUserText = u
                changed = true
            }
            if (rep.isNotEmpty()) {
                lastBotBubble = renderBotTurnBubbles(i, rep, animateEntry = false)
                changed = true
            }
        }
        if (!changed) return

        queuedOfflineMsg = null
        queuedOfflineMsgId = null
        retryBar.visibility = View.GONE
        currentTurnCount = serverArr.length()
        sessionActive = true
        openerAttemptedForSession = true
        applySessionMeta(r)
        updateStartModeUi()
        val latestRep = serverArr.optJSONObject(serverArr.length() - 1)?.optCleanString("reply").orEmpty().trim()
        if (latestRep.isNotEmpty()) renderTwoPathsChoices(latestRep)
        saveActiveSessionMirror()
        scrollToBottomIfUnlocked()
        refreshHudTextOnly()
        scheduleIdleNudge()
    }

    private fun syncMissingTurnsFromServer(preferLastTurnUpdate: Boolean = false) {
        if (isStreaming || isSyncingHistory || pendingServerMirrorRestore || !api.hasServerConfig() || api.offlineStealthMode) return
        isSyncingHistory = true
        Thread {
            val r = api.call("/private/history", "GET", null)
            runOnUiThread {
                isSyncingHistory = false
                if (isFinishing || isDestroyed || isStreaming || pendingServerMirrorRestore) return@runOnUiThread
                if (r != null) applyHistorySyncResult(r, preferLastTurnUpdate)
            }
        }.start()
    }

    private fun recoverTurnFromHistoryOrFail(
        targetTurnIdx: Int,
        base: String,
        prevReply: String?,
        bubble: TextView,
        err: String?,
        onEmpty: () -> Unit
    ) {
        Thread {
            val r = api.call("/private/history", "GET", null)
            runOnUiThread {
                if (isFinishing || isDestroyed) return@runOnUiThread
                val active = r?.optBoolean("active") == true
                val turnsArr = r?.optJSONArray("history")
                val turnObj = if (active && turnsArr != null && targetTurnIdx in 0 until turnsArr.length()) {
                    turnsArr.optJSONObject(targetTurnIdx)
                } else null
                val serverRep = turnObj?.optCleanString("reply").orEmpty().trim()
                val recovered = serverRep.isNotEmpty() && when {
                    !prevReply.isNullOrEmpty() -> serverRep != prevReply
                    base.isNotEmpty() -> serverRep.length > base.length
                    else -> true
                }
                if (recovered && r != null && turnsArr != null) {
                    val createdAt = (bubble.tag as? BubbleMeta)?.createdAtMs ?: System.currentTimeMillis()
                    lastBotBubble = renderBotTurnBubbles(
                        turnIndex = targetTurnIdx,
                        rawTurnText = serverRep,
                        replacingBubble = bubble,
                        createdAtMs = createdAt
                    )
                    queuedOfflineMsg = null
                    queuedOfflineMsgId = null
                    retryBar.visibility = View.GONE
                    sessionActive = true
                    openerAttemptedForSession = true
                    currentTurnCount = turnsArr.length()
                    applySessionMeta(r)
                    updateStartModeUi()
                    renderTwoPathsChoices(serverRep)
                    saveActiveSessionMirror()
                    scrollToBottomIfUnlocked()
                    refreshHudTextOnly()
                    scheduleIdleNudge()
                    if (turnsArr.length() > targetTurnIdx + 1) {
                        applyHistorySyncResult(r, preferLastTurnUpdate = true)
                    }
                } else {
                    onEmpty()
                    val cleanErr = err?.trim()?.takeIf { it.isNotEmpty() && !it.equals("null", ignoreCase = true) }
                    status.text = cleanErr ?: "Couldn't reach the desktop."
                }
            }
        }.start()
    }

    private fun offerCompareReroll(bubble: TextView, oldText: String, newText: String) {
        // Non-intrusive tap prompt in status or quick toggle dialog (#18)
        status.text = "Re-rolled! Tap Re-roll done? or long-press bubble to switch."
        AlertDialog.Builder(this)
            .setTitle("Compare re-roll")
            .setMessage("NEW:\n${newText.take(260)}\n\n───\nPREVIOUS:\n${oldText.take(260)}")
            .setPositiveButton("Keep new", null)
            .setNegativeButton("View previous") { _, _ ->
                AlertDialog.Builder(this).setTitle("Previous version").setMessage(oldText)
                    .setPositiveButton("Copy old") { _, _ -> PrivateCryptoVault.copyWithAutoClear(this, "Old reply", oldText) }
                    .setNegativeButton("Close", null).show()
            }.show()
    }

    private fun autoCycleBackdropIfNeeded() {
        val every = store.getInt("backdrop_cycle_turns", 0)
        if (every > 0 && currentTurnCount > 0 && currentTurnCount % every == 0) {
            backdropCycleIdx++
            showAvatar(selected())
        }
    }

    private fun applySessionMeta(obj: JSONObject?) {
        if (obj == null) return
        lastMetaJson = obj
        if (obj.has("turns")) currentTurnCount = obj.optInt("turns", currentTurnCount)
        if (obj.has("scene_state")) currentSceneState = obj.optCleanString("scene_state", currentSceneState).trim()
        if (obj.has("arc")) currentArc = obj.optCleanString("arc", currentArc).trim()
        if (obj.has("contradiction")) currentContradiction = obj.optCleanString("contradiction", "").trim()
        if (obj.has("ambient")) {
            val amb = obj.optCleanString("ambient", "").trim()
            if (amb.isNotEmpty() && !amb.equals(currentAmbient, ignoreCase = true)) {
                currentAmbient = amb
                updateAmbientScrim(effectiveAccent(currentPersona() ?: JSONObject()))
            }
        }
        if (obj.has("active_model")) activeModelName = obj.optCleanString("active_model", activeModelName).trim()
        obj.optJSONObject("cast_models")?.let { castModelsMap = it }
        if (obj.has("relationship_sheet")) {
            currentRelationshipSheet = obj.optCleanString("relationship_sheet", currentRelationshipSheet).trim()
        }
        val prevWaiting = waitingSecondReady
        waitingSecondReady = obj.optBoolean("waiting_second_ready", false)
        cast2Name = obj.optString("cast2_name", cast2Name).trim()
        if (waitingSecondReady && !prevWaiting && !isFinishing && !isDestroyed) {
            window.decorView.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
        }
        obj.optJSONArray("branches")?.let { bArr -> currentBranchesList = bArr; currentBranchesCount = bArr.length() }
        obj.optJSONObject("script_progress")?.let { spObj -> scriptIdx = spObj.optInt("idx", 0); scriptTotal = spObj.optInt("total", 0) }
        if (obj.has("history_pct")) currentHistoryPct = obj.optInt("history_pct", currentHistoryPct)
        obj.optJSONObject("event_timer")?.let { et ->
            val evNm = et.optString("event", "").trim()
            val tl = et.optInt("turns_left", 0)
            currentTimerLabel = if (evNm.isNotEmpty() && tl > 0) "${tl}t: ${evNm.take(18)}" else ""
        }
        val hitsArr = obj.optJSONArray("constraint_hits")
        currentConstraintWarn = if (hitsArr != null && hitsArr.length() > 0) hitsArr.optString(0) else ""
        sceneBadge.visibility = if (sessionActive || currentSceneState.isNotEmpty() || currentArc.isNotEmpty()) View.VISIBLE else View.GONE

        if (obj.has("tactic")) {
            val tac = obj.optCleanString("tactic", "").trim()
            if (tac.isNotEmpty()) currentTactic = tac
        }
        val mood = obj.optString("mood", "").trim()
        val inner = obj.optJSONObject("inner_state")
        val tension = inner?.optString("tension", "").orEmpty().trim()
        val want = inner?.optString("want", "").orEmpty().trim()
        if (want.isNotEmpty()) currentWant = want
        if (mood.isNotEmpty() || currentTactic.isNotEmpty() || tension.isNotEmpty()) updateMoodUi(mood, tension)
        val arr = obj.optJSONArray("chips")
        if (arr != null) {
            val parsed = ArrayList<String>()
            for (i in 0 until arr.length()) arr.optString(i, "").trim().takeIf { it.isNotEmpty() }?.let(parsed::add)
            currentChips = parsed.take(3)
            renderChips()
        } else if (waitingSecondReady != prevWaiting) renderChips()
        renderThumbBar()
        if (obj.has("unanswered_nudges")) unansweredNudges = obj.optInt("unanswered_nudges", unansweredNudges)
    }

    private fun refreshHudTextOnly() {
        val p = currentPersona()
        val nm = p?.optString("name").orEmpty().ifEmpty { "she" }
        val n = currentTurnCount
        val showPerf = store.getBoolean("show_perf_hud", false)
        val room = lastMetaJson.optString("room", "").trim()
        val clockStr = if (!lastMetaJson.isNull("clock_min")) {
            val cm = ((lastMetaJson.optInt("clock_min", 0) % 1440) + 1440) % 1440
            val hr24 = cm / 60
            val mn = cm % 60
            val ampm = if (hr24 < 12) "AM" else "PM"
            val hr12 = when { hr24 == 0 -> 12; hr24 > 12 -> hr24 - 12; else -> hr24 }
            String.format(java.util.Locale.US, "%d:%02d %s", hr12, mn, ampm)
        } else ""
        status.text = buildString {
            append(nm).append("  \u00b7  ").append(n).append(if (n == 1) " exchange" else " exchanges")
            if (currentMood.isNotEmpty()) append("  \u00b7  ").append(currentMood)
            fun shortModelTag(id: String): String = when (id) {
                "gemma4-26b-a4b-uncensored" -> "gemma4-26b"
                "gemma4-26b-a4b" -> "gemma4"
                "l3-8b-stheno-v3.2-cpu" -> "stheno-cpu"
                "l3-8b-stheno-v3.2" -> "stheno-8b"
                "mn-violet-lotus-12b" -> "violet-12b"
                "qwen3.5-9b-abliterated" -> "9b-ablit"
                "llama-3.1-8b-abliterated" -> "llama-8b"
                "qwen3-30b-a3b" -> "30b-moe"
                else -> id.take(12)
            }
            val castSummary = if (castModelsMap.length() >= 2) {
                val keys = castModelsMap.keys()
                val items = ArrayList<String>()
                while (keys.hasNext()) {
                    val sp = keys.next()
                    val mId = castModelsMap.optString(sp, "").trim()
                    if (sp.isNotEmpty() && mId.isNotEmpty()) {
                        items.add("${sp.substringBefore(" ")}[${shortModelTag(mId)}]")
                    }
                }
                items.joinToString("+")
            } else {
                shortModelTag(activeModelName)
            }
            if (castSummary.isNotEmpty()) append("  \u00b7  ").append(castSummary)
            if (room.isNotEmpty()) append("  \u00b7  ").append(room.take(20))
            if (clockStr.isNotEmpty()) append("  \u00b7  ").append(clockStr)
            if (currentHistoryPct > 0) append("  \u00b7  mem ").append(currentHistoryPct).append("%")
            if (currentTimerLabel.isNotEmpty()) append("  \u00b7  \u23f3 ").append(currentTimerLabel)
            if (scriptTotal > 0) append("  \u00b7  beat ").append(scriptIdx.coerceAtMost(scriptTotal)).append("/").append(scriptTotal)
            if (showPerf && lastTokS > 0.0) append("  \u00b7  ${lastTokS} t/s (${lastTtftMs}ms)")
            if (currentConstraintWarn.isNotEmpty()) append("  \u00b7  \u26a0 $currentConstraintWarn")
            else if (currentContradiction.isNotEmpty()) append("  \u00b7  \u26a0 fix queued")
        }
    }

    private fun refreshHud(fromFollowup: Boolean = false) {
        Thread {
            val st = api.call("/private/status", "GET", null)
            runOnUiThread {
                if (isFinishing || isDestroyed) return@runOnUiThread
                if (st != null && st.optBoolean("active", false)) {
                    sessionActive = true; applySessionMeta(st)
                    if (st.optBoolean("state_pending", false) && hudRefreshRetries < 2) {
                        hudRefreshRetries++
                        mainHandler.removeCallbacks(hudFollowupRunnable)
                        mainHandler.postDelayed(hudFollowupRunnable, 1800L)
                    } else if (!fromFollowup) hudRefreshRetries = 0
                }
                refreshHudTextOnly()
            }
        }.start()
    }

    // ---------------------------------------------------------- Chips, Thumb Bar & Tempo (#27-29, #63, #86)

    private val defaultQuickActions = listOf("Pull her close", "Whisper to her", "Kiss her", "Turn up the heat")

    private fun quickActions(): MutableList<String> {
        val raw = store.getString("quick_actions", null)
        if (raw.isNullOrEmpty()) return defaultQuickActions.toMutableList()
        return try {
            val a = JSONArray(raw)
            (0 until a.length()).mapNotNull { a.optString(it).trim().takeIf { s -> s.isNotEmpty() } }.toMutableList()
                .ifEmpty { defaultQuickActions.toMutableList() }
        } catch (_: Exception) { defaultQuickActions.toMutableList() }
    }

    private fun renderThumbBar() {
        thumbRow.removeAllViews()
        val p = currentPersona()
        val d = resources.displayMetrics.density
        val pace = p?.optInt("pace", 50) ?: 50
        val inten = p?.optInt("intensity", 50) ?: 50
        val leadMode = p?.optString("lead_mode", "shared").orEmpty().ifEmpty { "shared" }
        val replyLen = p?.optString("reply_length", "").orEmpty()
        val hasSecond = p?.optJSONObject("second") != null
        val spotlight = p?.optString("spotlight", "").orEmpty()

        fun addPill(label: String, highlight: Boolean = false, onClick: () -> Unit) {
            val tv = TextView(this).apply {
                text = label; textSize = 11f
                setTextColor(if (highlight) getColor(R.color.pv_text) else getColor(R.color.pv_text_dim))
                setBackgroundResource(R.drawable.bg_pill_p)
                setPadding((10 * d).toInt(), (5 * d).toInt(), (10 * d).toInt(), (5 * d).toInt())
                setOnClickListener { onClick() }
            }
            thumbRow.addView(tv, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { rightMargin = (6 * d).toInt() })
        }

        addPill("\ud83c\udfac Scenarios", highlight = true) { openScenarioSwitcherDialog() }
        addPill("\ud83c\udfad Cue") { showDirectorCueDialog() }
        if (hasSecond) {
            val n1 = p?.optString("name", "1st").orEmpty().take(8)
            val n2 = p?.optJSONObject("second")?.optString("name", "2nd").orEmpty().take(8)
            val n3 = p?.optJSONObject("third")?.optString("name", "").orEmpty().take(8)
            val sLbl = when (spotlight) {
                "first" -> "\u2b50 $n1"
                "second" -> "\u2b50 $n2"
                "third" -> if (n3.isNotEmpty()) "\u2b50 $n3" else "\u2b50 All"
                else -> if (n3.isNotEmpty()) "\u2b50 All" else "\u2b50 Both"
            }
            addPill(sLbl, highlight = spotlight.isNotEmpty()) { cycleSpotlight() }
            addPill("\ud83d\udcac Banter") { triggerInterject() }
        }
        if (scriptTotal > 0) {
            addPill("\u23ed Beat $scriptIdx/$scriptTotal", highlight = true) {
                vaultMgr.showScriptBeatEditor({ applySessionMeta(it); refreshHudTextOnly() }, { status.text = it })
            }
        }
        if (currentBranchesCount > 0) addPill("\u2387 Branches ($currentBranchesCount)", highlight = true) {
            vaultMgr.showBranchTreeDialog(currentTurnCount, currentBranchesList, { switchBranchByIdx(it) }, { showCheckpointsPicker() })
        }
        if (currentTimerLabel.isNotEmpty()) {
            addPill("\u23f3 $currentTimerLabel", highlight = true) { showTimerDialog() }
        }
        addPill("\ud83d\udcda Stories") { openStoriesHubDialog() }
        addPill("\ud83e\uddf0 Scene Tools") { openSceneToolsSheet() }
    }

    private fun loadHomePair(primary: String, others: List<Pair<String, String>>) {
        val byName = PrivateHomeCast.items().associate { it.second.optString("name") to it.second }
        val head = byName[primary] ?: return
        val obj = JSONObject(head.toString())
        val slots = listOf("second", "third")
        others.take(2).forEachIndexed { i, (name, rel) ->
            val src = byName[name] ?: return@forEachIndexed
            val copy = JSONObject(src.toString())
            copy.put("relation", rel)
            copy.remove("second"); copy.remove("third")
            obj.put(slots[i], copy)
        }
        val list = personas(); val at = list.length()
        list.put(at, obj); savePersonasArray(list)
        refreshPersonas(at); renderThumbBar(); renderChips()
        status.text = "Cast loaded: $primary + ${others.joinToString { it.first }}"
        if (!isStreaming) openScene()
    }

    private fun openFamilyHub() {
        val pairs = arrayOf(
            "Colleen + Tessa (mother, daughter)" to { loadHomePair("Colleen", listOf("Tessa" to "her daughter")) },
            "Naomi + Jessica (sisters)" to { loadHomePair("Naomi", listOf("Jessica" to "her little sister")) },
            "Colleen + Naomi + Jessica (whole house)" to {
                loadHomePair("Colleen", listOf("Naomi" to "her daughter", "Jessica" to "her daughter"))
            },
            "Wynter + Marriah (ex's daughter, her mother)" to { loadHomePair("Wynter", listOf("Mom" to "her mother, your ex")) },
            "Camaryn + Naomi (best friends)" to { loadHomePair("Camaryn", listOf("Naomi" to "her best friend")) }
        )
        AlertDialog.Builder(this).setTitle("Family hub")
            .setItems(pairs.map { it.first }.toTypedArray()) { _, w -> pairs[w].second() }
            .setNegativeButton("Close", null).show()
    }

    private fun openHomeCast() {
        val items = PrivateHomeCast.items()
        if (items.isEmpty()) return
        AlertDialog.Builder(this).setTitle("Home cast")
            .setItems(items.map { it.first }.toTypedArray()) { _, which ->
                val list = personas(); val at = list.length()
                list.put(at, JSONObject(items[which].second.toString()))
                savePersonasArray(list); refreshPersonas(at); renderThumbBar(); renderChips()
                status.text = "Loaded ${items[which].first.substringBefore(" (")}."
                if (!isStreaming) openScene()
            }
            .setNegativeButton("Close", null)
            .show()
    }

    private fun openSceneHub() {
        AlertDialog.Builder(this).setTitle("Scene")
            .setItems(arrayOf("Quick scenario & cast", "House, risk & tempo", "Switch her outfit",
                "Recap & continue", "Bookmark this moment", "Long-term arc / canon",
                "Switch backdrop", "Slideshow her album", "Quick start (last girl)",
                "Load home cast…", "Family hub…", "Eras…", "Timeline…", "Aliases & sources…",
                "Export era pack…", "World engine")) { _, w ->
                when (w) {
                    0 -> openScenarioSwitcherDialog()
                    1 -> openSceneToolsSheet()
                    2 -> {
                        val opts = listOf(
                            "" to "As described in the scene", "school" to "School uniform",
                            "sleep" to "Sleep clothes", "party" to "Dressed up", "swim" to "Swimsuit",
                            "shirt" to "His shirt only", "nothing" to "Nothing"
                        )
                        val cur = currentPersona() ?: return@setItems
                        val chosen = opts.indexOfFirst { it.first == cur.optString("outfit_set") }
                        AlertDialog.Builder(this).setTitle("She changes into…")
                            .setSingleChoiceItems(opts.map { it.second }.toTypedArray(), chosen) { d, which ->
                                val list = personas(); val idx = selected()
                                if (idx in 0 until list.length()) {
                                    list.put(idx, list.getJSONObject(idx).put("outfit_set", opts[which].first)
                                        .put("hair_state", "").put("makeup_state", ""))
                                    savePersonasArray(list)
                                }
                                status.text = "Outfit: ${opts[which].second}"
                                d.dismiss()
                            }.setNegativeButton("Cancel", null).show()
                    }
                    6 -> {
                        val cur = currentPersona() ?: return@setItems
                        val arr = cur.optJSONArray("backdrops") ?: JSONArray()
                        val current = cur.optString("backdrop_pic")
                        val labels = ArrayList<String>()
                        labels.add("No backdrop (plain wall)")
                        for (i in 0 until arr.length()) labels.add(File(arr.optString(i)).name.take(34))
                        AlertDialog.Builder(this).setTitle("Room backdrop")
                            .setItems(labels.toTypedArray()) { _, which ->
                                val list = personas(); val idx = selected()
                                if (idx in 0 until list.length()) {
                                    val path = if (which == 0) "" else arr.optString(which - 1)
                                    list.put(idx, list.getJSONObject(idx).put("backdrop_pic", path))
                                    savePersonasArray(list)
                                }
                                if (backdropAlpha() <= 0.01f) store.edit().putFloat("backdrop_alpha", 0.22f).apply()
                                showAvatar(selected()); status.text = if (which == 0) "Backdrop off." else "Backdrop: ${labels[which]}"
                            }.setNegativeButton("Cancel", null).show()
                    }
                    7 -> {
                        val cur = currentPersona() ?: return@setItems
                        val pics = picsOf(cur)
                        if (pics.isEmpty()) { status.text = "Her album is empty."; return@setItems }
                        galleryOverlay.openOrToggle(pics, 1)
                        galleryOverlay.startSlideshow()
                        status.text = "Slideshow — 4s per item."
                    }
                    9 -> openHomeCast()
                    10 -> openFamilyHub()
                    14 -> {
                        val cur = currentPersona() ?: return@setItems
                        val era = cur.optString("era_note").trim()
                        if (era.isEmpty()) { status.text = "Pick an era first."; return@setItems }
                        val name = cur.optString("name", "persona")
                        status.text = "Building era pack…"
                        Thread {
                            try {
                                val buf = java.io.ByteArrayOutputStream()
                                java.util.zip.ZipOutputStream(buf).use { z ->
                                    val persona = JSONObject(cur.toString())
                                    persona.remove("pics"); persona.remove("picture"); persona.remove("backdrops")
                                    persona.remove("backdrop_pic"); persona.remove("variants")
                                    z.putNextEntry(java.util.zip.ZipEntry("persona.json"))
                                    z.write(persona.toString(2).toByteArray()); z.closeEntry()
                                    val txt = StringBuilder()
                                    txt.append("Era: ").append(era).append("\n")
                                    txt.append("Age: ").append(cur.optString("age")).append("\n")
                                    val src = cur.optString("source")
                                    if (src.isNotEmpty()) txt.append("Source: ").append(src).append("\n")
                                    val al = cur.optString("aliases")
                                    if (al.isNotEmpty()) txt.append("Aliases: ").append(al).append("\n")
                                    z.putNextEntry(java.util.zip.ZipEntry("era.txt"))
                                    z.write(txt.toString().toByteArray()); z.closeEntry()
                                }
                                val bytes = buf.toByteArray()
                                runOnUiThread {
                                    exportDownload(name.replace(Regex("[^A-Za-z0-9_-]"), "_") + "-era.zip", bytes)
                                    status.text = "Era pack ready."
                                }
                            } catch (_: Exception) {
                                runOnUiThread { status.text = "Era export failed." }
                            }
                        }.start()
                    }
                    13 -> {
                        val cur = currentPersona() ?: return@setItems
                        val aliases = cur.optString("aliases").trim()
                        val sources = cur.optString("sources").trim()
                        val age = cur.optString("age")
                        val msg = buildString {
                            append("Age on card: ").append(age).append("\n\n")
                            append("Aliases: ").append(aliases.ifEmpty { "—" }).append("\n\n")
                            append("Sources:\n").append(sources.ifEmpty { "—" })
                        }
                        val cm = getSystemService(CLIPBOARD_SERVICE) as android.content.ClipboardManager
                        AlertDialog.Builder(this).setTitle("Aliases & sources")
                            .setMessage(msg)
                            .setPositiveButton("Copy aliases") { _, _ ->
                                cm.setPrimaryClip(android.content.ClipData.newPlainText("aliases", aliases))
                                status.text = "Aliases copied."
                            }
                            .setNeutralButton("Copy sources") { _, _ ->
                                cm.setPrimaryClip(android.content.ClipData.newPlainText("sources", sources))
                                status.text = "Sources copied."
                            }
                            .setNegativeButton("Close", null).show()
                    }
                    12 -> {
                        val cur = currentPersona() ?: return@setItems
                        val arr = cur.optJSONArray("variants") ?: JSONArray()
                        val entries = ArrayList<JSONObject>()
                        for (i in 0 until arr.length()) arr.optJSONObject(i)?.let { entries.add(it) }
                        entries.sortBy { it.optString("age").toIntOrNull() ?: 99 }
                        val labels = ArrayList<String>()
                        labels.add("➕ Add her current age to the timeline")
                        for (v in entries) {
                            val age = v.optString("age")
                            labels.add("$age — ${v.optString("note").ifEmpty { "as she was" }}" +
                                if (v.optString("source").isNotEmpty()) " \u29c9" else "")
                        }
                        AlertDialog.Builder(this).setTitle("Timeline")
                            .setItems(labels.toTypedArray()) { _, which ->
                                val list = personas(); val idx = selected()
                                if (idx !in 0 until list.length()) return@setItems
                                val p = list.getJSONObject(idx)
                                if (which == 0) {
                                    val note = EditText(this).apply { hint = "note (e.g. nine, hair down, kitchen)" }
                                    val src = EditText(this).apply { hint = "source link (optional)" }
                                    val box = LinearLayout(this).apply {
                                        orientation = LinearLayout.VERTICAL
                                        addView(note); addView(src)
                                    }
                                    AlertDialog.Builder(this).setTitle("Add ${cur.optString("age")} to the timeline").setView(box)
                                        .setPositiveButton("Add") { _, _ ->
                                            val vs = p.optJSONArray("variants") ?: JSONArray()
                                            vs.put(JSONObject().put("age", cur.optString("age"))
                                                .put("hair", cur.optString("hair"))
                                                .put("build", cur.optString("build"))
                                                .put("register", cur.optString("register"))
                                                .put("note", note.text.toString().trim())
                                                .put("source", src.text.toString().trim()))
                                            p.put("variants", vs)
                                            list.put(idx, p); savePersonasArray(list)
                                            status.text = "Timeline: ${cur.optString("age")} added."
                                        }.setNegativeButton("Cancel", null).show()
                                    return@setItems
                                }
                                val v = entries[which - 1]
                                p.put("era_note", v.optString("note"))
                                if (v.optString("age").isNotEmpty()) p.put("age", v.optString("age"))
                                if (v.optString("hair").isNotEmpty()) p.put("hair", v.optString("hair"))
                                if (v.optString("build").isNotEmpty()) p.put("build", v.optString("build"))
                                if (v.optString("register").isNotEmpty()) p.put("register", v.optString("register"))
                                p.optJSONObject("character")?.let { ch ->
                                    if (v.optString("age").isNotEmpty()) ch.put("age", v.optString("age"))
                                    if (v.optString("hair").isNotEmpty()) ch.put("hair", v.optString("hair"))
                                }
                                list.put(idx, p); savePersonasArray(list)
                                val src = v.optString("source")
                                if (src.isNotEmpty()) {
                                    val cm = getSystemService(CLIPBOARD_SERVICE) as android.content.ClipboardManager
                                    cm.setPrimaryClip(android.content.ClipData.newPlainText("source", src))
                                }
                                status.text = "Timeline: ${labels[which]}" + if (src.isNotEmpty()) " (source copied)" else ""
                            }.setNegativeButton("Close", null).show()
                    }
                    11 -> {
                        val cur = currentPersona() ?: return@setItems
                        val arr = cur.optJSONArray("variants") ?: JSONArray()
                        val labels = ArrayList<String>()
                        labels.add("Off — use her profile age/looks")
                        for (i in 0 until arr.length()) {
                            val v = arr.optJSONObject(i) ?: continue
                            labels.add((v.optString("note").ifEmpty { "age " + v.optString("age") }) +
                                if (v.optString("age").isNotEmpty()) " (${v.optString("age")})" else "")
                        }
                        AlertDialog.Builder(this).setTitle("Eras")
                            .setItems(labels.toTypedArray()) { _, which ->
                                val list = personas(); val idx = selected()
                                if (idx !in 0 until list.length()) return@setItems
                                val p = list.getJSONObject(idx)
                                if (which == 0) {
                                    p.remove("era_note")
                                } else {
                                    val v = arr.optJSONObject(which - 1) ?: return@setItems
                                    p.put("era_note", v.optString("note"))
                                    if (v.optString("age").isNotEmpty()) p.put("age", v.optString("age"))
                                    if (v.optString("hair").isNotEmpty()) p.put("hair", v.optString("hair"))
                                    if (v.optString("build").isNotEmpty()) p.put("build", v.optString("build"))
                                    if (v.optString("register").isNotEmpty()) p.put("register", v.optString("register"))
                                    p.optJSONObject("character")?.let { ch ->
                                        if (v.optString("age").isNotEmpty()) ch.put("age", v.optString("age"))
                                        if (v.optString("hair").isNotEmpty()) ch.put("hair", v.optString("hair"))
                                    }
                                }
                                list.put(idx, p); savePersonasArray(list)
                                status.text = if (which == 0) "Era off." else "Era: ${labels[which]}"
                            }.setNegativeButton("Close", null).show()
                    }
                    8 -> {
                        val name = store.getString("last_girl", "").orEmpty()
                        val list = personas()
                        var at = -1
                        for (i in 0 until list.length()) if (list.getJSONObject(i).optString("name") == name) at = i
                        if (at < 0) { status.text = "No previous girl yet."; return@setItems }
                        store.edit().putInt("selected", at).apply()
                        refreshPersonas(at); renderThumbBar()
                        if (!isStreaming) openScene()
                        status.text = "Back to $name, same room and outfit."
                    }
                    3 -> {
                        val cur = currentPersona() ?: return@setItems
                        status.text = "Writing recap…"
                        Thread {
                            val r = api.call("/private/recap", "POST", JSONObject().put("persona", cur), 180_000)
                            runOnUiThread {
                                val recap = r?.optString("recap").orEmpty().trim()
                                if (recap.isEmpty()) { status.text = "Recap failed."; return@runOnUiThread }
                                val list = personas(); val idx = selected()
                                if (idx in 0 until list.length()) {
                                    list.put(idx, list.getJSONObject(idx).put("recap", recap))
                                    savePersonasArray(list)
                                }
                                AlertDialog.Builder(this).setTitle("Saved for next time")
                                    .setMessage(recap).setPositiveButton("Continue", null).show()
                                status.text = "Recap saved."
                            }
                        }.start()
                    }
                    4 -> {
                        val cur = currentPersona() ?: return@setItems
                        val snap = "room: " + cur.optString("scene_home").ifEmpty { "?" } +
                            "; wearing: " + cur.optString("outfit_set").ifEmpty { "as described" } +
                            "; hair: " + cur.optString("hair_state").ifEmpty { "?" } +
                            "; risk " + cur.optInt("risk", 50)
                        val list = personas(); val idx = selected()
                        if (idx in 0 until list.length()) {
                            list.put(idx, list.getJSONObject(idx).put("bookmark", snap))
                            savePersonasArray(list)
                        }
                        status.text = "Bookmarked: $snap"
                    }
                    5 -> {
                        val cur = currentPersona() ?: return@setItems
                        val et = EditText(this).apply {
                            hint = "Running story so far / canon that must not change"
                            setText(cur.optString("arc"))
                            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_MULTI_LINE
                            minLines = 3
                        }
                        AlertDialog.Builder(this).setTitle("Long-term arc")
                            .setView(et)
                            .setPositiveButton("Save") { _, _ ->
                                val list = personas(); val idx = selected()
                                if (idx in 0 until list.length()) {
                                    list.put(idx, list.getJSONObject(idx).put("arc", et.text.toString().trim()))
                                    savePersonasArray(list)
                                }
                                status.text = "Arc saved."
                            }.setNegativeButton("Cancel", null).show()
                    }
                    else -> openWorldHub()
                }
            }
            .setNegativeButton("Close", null)
            .show()
    }

    private fun openScenarioSwitcherDialog() {
        val p = currentPersona()
        val curScen = p?.optCleanString("scenario").orEmpty()
        val items = arrayOf(
            "✏ Edit / Set live Scenario & Outfits (starts fresh)",
            "🎯 Drop-in Quick Starters (bar, penthouse, cabin, office)",
            "📖 Story Scripts & Saved Scenarios",
            "🎭 Load Scenario Genre Template (Scene Play)"
        )
        AlertDialog.Builder(this)
            .setTitle(if (curScen.isNotEmpty()) "Scenario: ${curScen.take(36)}" else "Scenarios & Setups")
            .setItems(items) { _, w ->
                when (w) {
                    0 -> {
                        if (p == null) { editPersona(-1); return@setItems }
                        val et = EditText(this).apply {
                            hint = "Place, what she's/they're wearing, vibe & opening setup…"
                            minLines = 3
                            setText(curScen)
                        }
                        AlertDialog.Builder(this).setTitle("Set Scenario (keeps her persona)")
                            .setView(et)
                            .setPositiveButton("Apply & Start") { _, _ ->
                                val nextScen = et.text.toString().trim()
                                val list = personas(); val idx = selected().coerceAtLeast(0)
                                val updated = JSONObject(p.toString()).put("scenario", nextScen)
                                if (idx in 0 until list.length()) { list.put(idx, updated); savePersonasArray(list); refreshPersonas(idx) }
                                transcript.removeAllViews(); lastBotBubble = null; lastUserBubble = null
                                currentTurnCount = 0; sessionActive = false; openerAttemptedForSession = false
                                openScene(force = true)
                            }
                            .setNegativeButton("Cancel", null).show()
                    }
                    1 -> showDropInStarters()
                    2 -> showScriptsDialog()
                    else -> PrivateImmersion.openSceneEngineDialog(
                        this, api, store, lastMetaJson,
                        p?.optJSONObject("second")?.optString("name")?.trim()?.isNotEmpty() == true,
                        onMetaApplied = { m -> applySessionMeta(m); refreshHudTextOnly() },
                        onStreamTwist = { path, body -> startTwistOrPingStream(path, body) },
                        onStatus = { status.text = it },
                        onScenarioLoaded = { title, room, roleGoal ->
                            refreshHudTextOnly()
                            if (!sessionActive && transcript.childCount == 0) {
                                currentPersona()?.let { curP ->
                                    val list = personas(); val idx = selected().coerceAtLeast(0)
                                    val updated = JSONObject(curP.toString()).put("scenario", "$room — $roleGoal")
                                    if (idx in 0 until list.length()) { list.put(idx, updated); savePersonasArray(list); refreshPersonas(idx) }
                                }
                                openScene(force = true)
                            } else {
                                addBubbleView("[Scenario loaded: $title — $room]", false, stageNote = true)
                                scrollToBottomIfUnlocked()
                            }
                        }
                    )
                }
            }.setNegativeButton("Close", null).show()
    }

    private fun openStoriesHubDialog() {
        AlertDialog.Builder(this).setTitle("Stories & Scripts")
            .setItems(arrayOf(
                "📚 Homemade Story Studio (.docx / acts / cast)",
                "📖 Story Scripts & Saved Scenarios",
                "💾 Browse Saved Chat Stories"
            )) { _, w ->
                when (w) {
                    0 -> openStoryStudio()
                    1 -> showScriptsDialog()
                    else -> openSavedBrowser()
                }
            }.setNegativeButton("Close", null).show()
    }

    private fun openSceneToolsSheet() {
        val p = currentPersona()
        val hasSecond = p?.optJSONObject("second")?.optString("name")?.trim()?.isNotEmpty() == true
        val pace = p?.optInt("pace", 50) ?: 50
        val inten = p?.optInt("intensity", 50) ?: 50
        val leadMode = p?.optString("lead_mode", "shared") ?: "shared"
        val replyLen = p?.optString("reply_length", "") ?: ""
        val autoSpeak = store.getBoolean("auto_tts_enabled", false)
        val autoSpeakItem = "🔊 Auto-speak voices: ${if (autoSpeak) "ON" else "OFF"}"
        val opts = ArrayList<String>().apply {
            add("🔥 Scene Play (Twists, Contract, Dials, Genres)")
            add("⚡ Tempo & Intensity (${when { pace <= 33 -> "Slow burn"; pace >= 67 -> "Fast"; else -> "Natural" }} · ${when { inten <= 33 -> "Soft"; inten >= 67 -> "Intense"; else -> "Mid" }})")
            add("🎬 Lead: ${when (leadMode) { "her" -> "Her"; "me" -> "Me"; else -> "Shared" }}")
            add("📏 Reply length: ${when (replyLen) { "short" -> "Short"; "long" -> "Long"; "medium" -> "Medium"; else -> "Auto (1-2 para)" }}")
            add("🌍 Living World, Floorplan & Trio")
            add("👗 Change Outfit / Wardrobe")
            add("✋ Gesture Wheel")
            add("⏳ Event Timer")
            add("🧠 OOC Brainstorm")
            add("💭 Peek Her Thought")
            add("👁 Silent Gaze")
            add(autoSpeakItem)
            if (hasSecond) add("🤫 Whisper to 2nd Girl")
            add("📝 Edit Quick Taps Bar")
        }
        AlertDialog.Builder(this).setTitle("Scene Tools")
            .setItems(opts.toTypedArray()) { _, w ->
                when (opts[w]) {
                    opts[0] -> PrivateImmersion.openSceneEngineDialog(
                        this, api, store, lastMetaJson, hasSecond,
                        onMetaApplied = { m -> applySessionMeta(m); refreshHudTextOnly() },
                        onStreamTwist = { path, body -> startTwistOrPingStream(path, body) },
                        onStatus = { status.text = it },
                        onScenarioLoaded = { title, room, roleGoal ->
                            refreshHudTextOnly()
                            if (!sessionActive && transcript.childCount == 0) {
                                currentPersona()?.let { curP ->
                                    val list = personas(); val idx = selected().coerceAtLeast(0)
                                    val updated = JSONObject(curP.toString()).put("scenario", "$room — $roleGoal")
                                    if (idx in 0 until list.length()) { list.put(idx, updated); savePersonasArray(list); refreshPersonas(idx) }
                                }
                                openScene(force = true)
                            } else {
                                addBubbleView("[Scenario loaded: $title — $room]", false, stageNote = true)
                                scrollToBottomIfUnlocked()
                            }
                        }
                    )
                    opts[1] -> pickLiveTempo()
                    opts[2] -> cycleLeadMode()
                    opts[3] -> cycleReplyLength()
                    opts[4] -> openWorldHub()
                    opts[5] -> showWardrobeDialog()
                    opts[6] -> openGestureWheelDialog()
                    opts[7] -> showTimerDialog()
                    opts[8] -> showOocDialog()
                    opts[9] -> showPeekThoughtDialog()
                    opts[10] -> if (!isStreaming) sendMessageText("[Silence: holds steady, unreadable eye contact without speaking]")
                    autoSpeakItem -> {
                        val next = !autoSpeak
                        store.edit().putBoolean("auto_tts_enabled", next).apply()
                        if (!next) tts?.stop()
                        status.text = if (next) "Auto-speak voices ON (per-girl pitch)." else "Auto-speak voices OFF."
                    }
                    "🤫 Whisper to 2nd Girl" -> insertWhisperPrefix()
                    else -> editQuickActionsDialog()
                }
            }.setNegativeButton("Close", null).show()
    }

    private fun cycleSpotlight() {
        val p = currentPersona() ?: return
        val hasThird = p.optJSONObject("third")?.optString("name")?.trim()?.isNotEmpty() == true
        val cur = p.optString("spotlight", "")
        val next = when (cur) {
            "" -> "first"
            "first" -> "second"
            "second" -> if (hasThird) "third" else ""
            else -> ""
        }
        updatePersonaSetting("spotlight", next)
        status.text = "Spotlight: ${next.ifEmpty { "balanced" }}."
    }

    private fun insertWhisperPrefix() {
        val p = currentPersona() ?: return
        val n2 = p.optJSONObject("second")?.optString("name")?.trim().orEmpty().ifEmpty { return }
        val pre = "@$n2 (quietly): "
        input.setText(pre + input.text.toString())
        input.setSelection(input.text.length)
        input.requestFocus()
    }

    private fun renderChips() {
        chipsRow.removeAllViews()
        val accent = effectiveAccent(currentPersona() ?: JSONObject())
        val d = resources.displayMetrics.density

        fun addChip(label: String, textToSend: String, dynamic: Boolean = false, onLong: (() -> Unit)? = null) {
            val tv = TextView(this).apply {
                text = label; textSize = 12f
                setTextColor(getColor(if (dynamic) R.color.pv_text else R.color.pv_text_dim))
                background = GradientDrawable().apply {
                    cornerRadius = dpF(16f)
                    setColor(if (dynamic) blendColor(getColor(R.color.pv_surface_hi), accent, 0.14f) else getColor(R.color.pv_surface_hi))
                    setStroke(dpF(1.2f).toInt(), if (dynamic) blendColor(getColor(R.color.pv_line), accent, 0.65f) else getColor(R.color.pv_line))
                }
                setPadding((12 * d).toInt(), (6 * d).toInt(), (12 * d).toInt(), (6 * d).toInt())
                setOnClickListener { if (!isStreaming) sendMessageText(textToSend) }
                setOnLongClickListener {
                    status.text = "Chip preview: \"$textToSend\""
                    onLong?.invoke()
                    true
                }
            }
            chipsRow.addView(tv, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { rightMargin = (7 * d).toInt() })
        }

        // Category filter pill (#28)
        val cats = arrayOf("All", "Dialogue", "Action", "Pacing")
        val catBtn = TextView(this).apply {
            text = "[$chipCategory]"; textSize = 11f; setTextColor(accent)
            setPadding((8 * d).toInt(), (5 * d).toInt(), (8 * d).toInt(), (5 * d).toInt())
            setOnClickListener {
                val i = cats.indexOf(chipCategory)
                chipCategory = cats[(i + 1) % cats.size]
                renderChips()
            }
        }
        chipsRow.addView(catBtn)

        if (waitingSecondReady && cast2Name.isNotEmpty()) {
            addChip("\u2728 Bring $cast2Name in", "Bring $cast2Name into the room now.", dynamic = true)
        }
        for (c in currentChips) addChip("\u2728 $c", c, dynamic = true)

        val customs = quickActions().filter { item ->
            when (chipCategory) {
                "Dialogue" -> item.contains("\"") || item.contains("whisper", true) || item.contains("tell", true) || item.contains("say", true)
                "Action" -> !item.contains("slow", true) && !item.contains("heat", true)
                "Pacing" -> item.contains("slow", true) || item.contains("heat", true) || item.contains("closer", true)
                else -> true
            }
        }
        for (c in customs) {
            if (currentChips.none { it.equals(c, ignoreCase = true) }) addChip(c, c, dynamic = false)
        }
    }

    private fun updatePersonaSetting(key: String, value: String) {
        val list = personas(); val idx = selected()
        if (idx in 0 until list.length()) {
            list.put(idx, list.getJSONObject(idx).put(key, value))
            savePersonasArray(list)
        }
        Thread { api.call("/private/tempo", "POST", JSONObject().put(key, value)) }.start()
        renderThumbBar()
    }

    private fun cycleLeadMode() {
        val cur = currentPersona()?.optString("lead_mode", "shared") ?: "shared"
        val next = when (cur) { "shared" -> "her"; "her" -> "me"; else -> "shared" }
        updatePersonaSetting("lead_mode", next)
        status.text = when (next) { "her" -> "She leads the scene."; "me" -> "You steer."; else -> "Shared pacing." }
    }

    private fun cycleReplyLength() {
        val cur = currentPersona()?.optString("reply_length", "") ?: ""
        val next = when (cur) { "" -> "short"; "short" -> "medium"; "medium" -> "long"; else -> "" }
        updatePersonaSetting("reply_length", next)
        status.text = "Reply length: ${next.ifEmpty { "Auto" }}."
    }

    private fun pickLiveTempo() {
        val p = currentPersona() ?: JSONObject()
        val intenSeek = android.widget.SeekBar(this).apply { max = 100; progress = p.optInt("intensity", 50) }
        val paceSeek = android.widget.SeekBar(this).apply { max = 100; progress = p.optInt("pace", 50) }
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL; setPadding(44, 16, 44, 12)
            addView(TextView(this@PrivateChatActivity).apply { text = "Pace — slow burn ··· fast"; setTextColor(getColor(R.color.pv_text)) })
            addView(paceSeek)
            addView(TextView(this@PrivateChatActivity).apply { text = "Intensity — soft ··· explicit"; setTextColor(getColor(R.color.pv_text)) })
            addView(intenSeek)
        }
        AlertDialog.Builder(this).setTitle("Live tempo & intensity").setView(box)
            .setPositiveButton("Apply") { _, _ ->
                val list = personas(); val idx = selected()
                if (idx in 0 until list.length()) {
                    list.put(idx, list.getJSONObject(idx).put("pace", paceSeek.progress).put("intensity", intenSeek.progress))
                    savePersonasArray(list)
                }
                Thread { api.call("/private/tempo", "POST", JSONObject().put("pace", paceSeek.progress).put("intensity", intenSeek.progress)) }.start()
                renderThumbBar(); status.text = "Live pacing updated."
            }
            .setNegativeButton("Cancel", null).show()
    }

    private fun editQuickActionsDialog() {
        val et = EditText(this).apply {
            minLines = 5; hint = "One custom tap per line (order preserved)"
            setText(quickActions().joinToString("\n"))
        }
        AlertDialog.Builder(this).setTitle("Reorder or edit custom taps")
            .setView(et)
            .setPositiveButton("Save") { _, _ ->
                val lines = et.text.toString().lines().map { it.trim() }.filter { it.isNotEmpty() }.take(16)
                store.edit().putString("quick_actions", JSONArray(lines).toString()).apply()
                renderChips()
            }
            .setNeutralButton("Reset") { _, _ ->
                store.edit().remove("quick_actions").apply(); renderChips()
            }
            .setNegativeButton("Cancel", null).show()
    }

    // ---------------------------------------------------------- Scene, Branching, Scripts, Saved, Checkpoints, Voice (#25, #82, #84, #89, #95, #96)

    private fun launchVoiceInput() {
        try {
            val intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
                putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
                putExtra(RecognizerIntent.EXTRA_PREFER_OFFLINE, true)
                putExtra(RecognizerIntent.EXTRA_PROMPT, "Speak your line…")
            }
            voiceLauncher.launch(intent)
        } catch (_: Exception) {
            status.text = "On-device voice recognizer not available."
        }
    }

    private fun warmSelectedPersona(p: JSONObject? = currentPersona()) {
        val persona = p ?: return
        Thread {
            api.call(
                "/private/warmup",
                "POST",
                JSONObject().put("persona", buildPersona(persona)).put("unfiltered", persona.optBoolean("unfiltered")),
                readTimeoutMs = 15_000
            )
        }.start()
    }

    private fun pingServerHealth(toastFeedback: Boolean) {
        Thread {
            val st = api.pingHealth()
            runOnUiThread {
                if (isFinishing || isDestroyed) return@runOnUiThread
                val col = when (st) {
                    PrivateApiClient.HealthState.GREEN -> 0xFF35F0C0.toInt()
                    PrivateApiClient.HealthState.AMBER -> 0xFFFFC24B.toInt()
                    else -> 0xFFFF6B8A.toInt()
                }
                healthDot.setTextColor(col)
                if (toastFeedback) {
                    status.text = when (st) {
                        PrivateApiClient.HealthState.GREEN -> "Desktop server healthy."
                        PrivateApiClient.HealthState.AMBER -> "Desktop server slow / busy."
                        else -> "Desktop server unreachable."
                    }
                }
            }
        }.start()
    }

    private fun triggerSilentWarmup() {
        val p = currentPersona() ?: return
        Thread { api.call("/private/warmup", "POST", JSONObject().put("persona", buildPersona(p)).put("unfiltered", p.optBoolean("unfiltered"))) }.start()
    }

    private fun showSceneDialog() {
        val et = EditText(this).apply { hint = "Describe setting, positions, or continuity…"; minLines = 3; setText(currentSceneState) }
        AlertDialog.Builder(this).setTitle("Live scene continuity").setView(et)
            .setPositiveButton("Update") { _, _ ->
                Thread {
                    val r = api.call("/private/scene", "POST", JSONObject().put("scene_state", et.text.toString().trim()))
                    runOnUiThread { if (r?.optBoolean("ok") == true) { applySessionMeta(r); status.text = "Scene updated." } }
                }.start()
            }
            .setNegativeButton("Close", null).show()
    }

    private fun showDirectorCueDialog() {
        val quickCues = arrayOf("Raise the tension", "Move somewhere more private", "Slow things down", "Sudden knock outside", "Custom direction\u2026")
        AlertDialog.Builder(this).setTitle("Direct the scene (out of character)")
            .setItems(quickCues) { _, which ->
                if (which < quickCues.size - 1) sendMessageText("/cue ${quickCues[which]}")
                else {
                    val et = EditText(this).apply { hint = "e.g. Rain starts outside" }
                    AlertDialog.Builder(this).setTitle("Director cue").setView(et)
                        .setPositiveButton("Apply") { _, _ -> et.text.toString().trim().takeIf { it.isNotEmpty() }?.let { sendMessageText("/cue $it") } }
                        .setNegativeButton("Cancel", null).show()
                }
            }.setNegativeButton("Cancel", null).show()
    }

    private fun showBranchDialog(targetBubble: TextView) {
        if (isStreaming) return
        val meta = targetBubble.tag as? BubbleMeta ?: return
        val rawText = meta.rawText
        val copyItem = "Copy (auto-clears clipboard in 30s)"
        val pinMem = "\ud83d\udccc Pin to permanent memory"
        val bookmarkItem = "\u2605 Bookmark moment"
        val spName = meta.speakerName.trim()
        val isMulti = (currentPersona()?.let { speakerPairsFor(it).size } ?: 0) >= 2 && spName.isNotEmpty()
        val rerollOnlyItem = "🔄 Re-roll only $spName"
        val nudgeOnlyItem = "💬 Let only $spName reply next"
        val speakBubbleItem = "🔊 Speak aloud"
        val opts = if (meta.isUser) {
            arrayOf("Inline edit line", "Edit & branch from here", "Rewind before this", bookmarkItem, pinMem, copyItem)
        } else {
            ArrayList<String>().apply {
                if (isMulti && meta.turnIndex == currentTurnCount - 1) add(rerollOnlyItem)
                if (isMulti) add(nudgeOnlyItem)
                add(speakBubbleItem)
                addAll(listOf("Inline edit reply", "Partial re-roll (keep first half)", "Replay from another girl's eyes", "Branch from here", "Re-roll from here", bookmarkItem, pinMem, copyItem))
            }.toTypedArray()
        }
        AlertDialog.Builder(this).setTitle(if (isMulti && !meta.isUser) "$spName — options" else "Message options")
            .setItems(opts) { _, which ->
                when (opts[which]) {
                    rerollOnlyItem -> rerollSingleSpeaker(spName, targetBubble, meta.turnIndex, meta.createdAtMs)
                    nudgeOnlyItem -> nudgeSingleSpeaker(spName)
                    speakBubbleItem -> speakSingleSegment(meta.displayText, meta.speakerIdx.coerceAtLeast(1), flush = true, speakerName = spName)
                    copyItem -> {
                        PrivateCryptoVault.copyWithAutoClear(this, "Private chat", rawText) {
                            status.text = "Clipboard cleared after 30s."
                        }
                        status.text = "Copied (wipes from clipboard in 30s)."
                    }
                    bookmarkItem -> addBookmark(rawText)
                    pinMem -> pinBubbleToMemory(rawText)
                    "Inline edit line", "Inline edit reply" -> {
                        val et = EditText(this).apply { setText(rawText); minLines = 3 }
                        AlertDialog.Builder(this).setTitle("Inline edit turn #${meta.turnIndex + 1}").setView(et)
                            .setPositiveButton("Save edit") { _, _ ->
                                val newTxt = et.text.toString().trim()
                                if (newTxt.isEmpty()) return@setPositiveButton
                                val body = JSONObject().put("idx", meta.turnIndex).put(if (meta.isUser) "user" else "reply", newTxt)
                                Thread {
                                    val r = api.call("/private/edit_turn", "POST", body)
                                    runOnUiThread {
                                        if (r?.optBoolean("ok") == true) {
                                            if (meta.isUser) {
                                                val updatedMeta = meta.copy(rawText = newTxt, displayText = newTxt)
                                                targetBubble.tag = updatedMeta
                                                renderBubbleText(targetBubble, updatedMeta)
                                            } else {
                                                val wasLast = (targetBubble == lastBotBubble) || (meta.turnIndex == currentTurnCount - 1)
                                                val b = renderBotTurnBubbles(meta.turnIndex, newTxt, replacingBubble = targetBubble, createdAtMs = meta.createdAtMs)
                                                if (wasLast) lastBotBubble = b
                                            }
                                            saveActiveSessionMirror()
                                            status.text = "Turn edited inline."
                                        } else status.text = "Couldn't edit turn."
                                    }
                                }.start()
                            }.setNegativeButton("Cancel", null).show()
                    }
                    "Partial re-roll (keep first half)" -> {
                        val half = rawText.take((rawText.length / 2).coerceAtLeast(30)).trim()
                        val et = EditText(this).apply { setText(half); minLines = 2 }
                        AlertDialog.Builder(this).setTitle("Keep opening text & re-roll rest").setView(et)
                            .setPositiveButton("Re-roll continuation") { _, _ ->
                                val pref = et.text.toString().trim()
                                status.text = "Re-rolling continuation\u2026"
                                Thread {
                                    val r = api.call("/private/partial_reroll", "POST", JSONObject().put("keep_prefix", pref).put("persona", currentPersona()?.let { buildPersona(it) }))
                                    runOnUiThread {
                                        val ans = r?.optString("answer").orEmpty().trim()
                                        if (ans.isNotEmpty()) {
                                            val wasLast = (targetBubble == lastBotBubble) || (meta.turnIndex == currentTurnCount - 1)
                                            val b = renderBotTurnBubbles(meta.turnIndex, ans, replacingBubble = targetBubble, createdAtMs = meta.createdAtMs)
                                            if (wasLast) lastBotBubble = b
                                            renderTwoPathsChoices(ans)
                                            saveActiveSessionMirror()
                                            status.text = "Partial re-roll done."
                                        } else status.text = "Partial re-roll failed."
                                    }
                                }.start()
                            }.setNegativeButton("Cancel", null).show()
                    }
                    "Edit & branch from here" -> {
                        val pre = if (rawText.startsWith("[Stage:") && rawText.endsWith("]")) "/cue " + rawText.removePrefix("[Stage:").removeSuffix("]").trim() else rawText
                        val et = EditText(this).apply { setText(pre); setSelection(pre.length) }
                        AlertDialog.Builder(this).setTitle("Edit & branch").setView(et)
                            .setPositiveButton("Branch") { _, _ -> et.text.toString().trim().takeIf { it.isNotEmpty() }?.let { rewindTo(meta.turnIndex) { sendMessageText(it) } } }
                            .setNegativeButton("Cancel", null).show()
                    }
                    "Rewind before this" -> rewindTo(meta.turnIndex)
                    "Branch from here" -> rewindTo(meta.turnIndex + 1)
                    "Replay from another girl's eyes" -> replayPovForTurn(meta.turnIndex)
                    else -> rewindTo(meta.turnIndex + 1) { reroll(null) }
                }
            }.setNegativeButton("Cancel", null).show()
    }

    private fun rerollSingleSpeaker(speakerName: String, targetBubble: TextView, turnIndex: Int, createdAtMs: Long) {
        val p = currentPersona() ?: return
        status.text = "Re-rolling $speakerName…"
        Thread {
            val body = JSONObject().put("speaker_name", speakerName).put("persona", buildPersona(p)).put("unfiltered", p.optBoolean("unfiltered"))
            val r = api.call("/private/reroll_speaker", "POST", body, readTimeoutMs = 120_000)
            runOnUiThread {
                val ans = r?.optCleanString("answer").orEmpty().trim()
                if (r?.optBoolean("ok") == true && ans.isNotEmpty()) {
                    val wasLast = (turnIndex == currentTurnCount - 1)
                    val b = renderBotTurnBubbles(turnIndex, ans, replacingBubble = targetBubble, createdAtMs = createdAtMs)
                    if (wasLast) lastBotBubble = b
                    applySessionMeta(r); saveActiveSessionMirror(); status.text = "Re-rolled $speakerName."
                } else {
                    val msg = r?.optCleanString("error")?.ifEmpty { "Couldn't re-roll $speakerName." } ?: "Couldn't re-roll $speakerName."
                    Toast.makeText(this, msg, Toast.LENGTH_SHORT).show()
                    status.text = msg
                }
            }
        }.start()
    }

    private fun nudgeSingleSpeaker(speakerName: String) {
        val p = currentPersona() ?: return
        status.text = "Prompting $speakerName…"
        val placeholder = addBubbleView("\u2026", false, turnIndex = currentTurnCount, speakerName = speakerName)
        Thread {
            val body = JSONObject().put("speaker_name", speakerName).put("persona", buildPersona(p)).put("unfiltered", p.optBoolean("unfiltered"))
            val r = api.call("/private/nudge_speaker", "POST", body, readTimeoutMs = 120_000)
            runOnUiThread {
                val ans = r?.optCleanString("answer").orEmpty().trim()
                if (r?.optBoolean("ok") == true && ans.isNotEmpty()) {
                    val rendered = renderBotTurnBubbles(currentTurnCount, ans, replacingBubble = placeholder)
                    lastBotBubble = rendered
                    sessionActive = true
                    applySessionMeta(r); refreshHudTextOnly(); saveActiveSessionMirror()
                    status.text = "$speakerName replied."
                } else {
                    transcript.removeView(placeholder)
                    val msg = r?.optCleanString("error")?.ifEmpty { "Couldn't prompt $speakerName." } ?: "Couldn't prompt $speakerName."
                    Toast.makeText(this, msg, Toast.LENGTH_SHORT).show()
                    status.text = msg
                }
            }
        }.start()
    }

    private fun pinBubbleToMemory(rawText: String) {
        val pName = currentPersona()?.optString("name", "").orEmpty().ifEmpty { return }
        val snippet = rawText.replace("\n", " ").trim().take(180)
        Thread {
            val r = api.call("/private/memory/pin", "POST", JSONObject().put("name", pName).put("fact", snippet))
            runOnUiThread { status.text = if (r?.optBoolean("ok") == true) "Pinned to $pName's memory." else "Couldn't pin memory." }
        }.start()
    }

    private fun rewindTo(keepTurns: Int, afterDone: (() -> Unit)? = null) {
        if (isStreaming) return
        cancelIdleNudge()
        Thread {
            val r = api.call("/private/rewind", "POST", JSONObject().put("keep_turns", keepTurns))
            runOnUiThread {
                if (isFinishing || isDestroyed) return@runOnUiThread
                if (r?.optBoolean("ok") != true) { status.text = "Couldn't rewind."; return@runOnUiThread }
                for (i in transcript.childCount - 1 downTo 0) {
                    val v = transcript.getChildAt(i)
                    val bm = v.tag as? BubbleMeta
                    if (bm == null || bm.turnIndex >= keepTurns) transcript.removeViewAt(i)
                }
                currentTurnCount = keepTurns; sessionActive = keepTurns > 0
                applySessionMeta(r); refreshHudTextOnly(); updateStartModeUi(); scheduleIdleNudge()
                afterDone?.invoke()
            }
        }.start()
    }

    private fun switchBranchByIdx(which: Int) {
        Thread {
            val r = api.call("/private/branch/switch", "POST", JSONObject().put("branch_idx", which))
            runOnUiThread {
                if (r?.optBoolean("ok") != true) { status.text = "Couldn't switch branch."; return@runOnUiThread }
                populateTranscriptFromArray(r.optJSONArray("history") ?: JSONArray())
                applySessionMeta(r); updateStartModeUi(); refreshHudTextOnly()
                status.text = "Switched timeline branch."
            }
        }.start()
    }

    private fun showCheckpointsPicker() {
        Thread {
            val r = api.call("/private/checkpoints", "GET", null)
            val arr = r?.optJSONArray("checkpoints") ?: JSONArray()
            runOnUiThread {
                if (arr.length() == 0) { status.text = "Auto-checkpoints appear every 10 turns."; return@runOnUiThread }
                val labels = (0 until arr.length()).map { "Turn ${arr.getJSONObject(it).optInt("at")} checkpoint" }
                AlertDialog.Builder(this).setTitle("10-turn RAM checkpoints")
                    .setItems(labels.toTypedArray()) { _, idx ->
                        Thread {
                            val res = api.call("/private/checkpoints", "POST", JSONObject().put("idx", idx))
                            runOnUiThread {
                                if (res?.optBoolean("ok") == true) {
                                    populateTranscriptFromArray(res.optJSONArray("history") ?: JSONArray())
                                    applySessionMeta(res); status.text = "Restored ${labels[idx]}."
                                }
                            }
                        }.start()
                    }.setNegativeButton("Cancel", null).show()
            }
        }.start()
    }

    private fun populateTranscriptFromArray(arr: JSONArray) {
        autoScrollLocked = false
        jumpBottomBtn.visibility = View.GONE
        transcript.removeAllViews(); lastBotBubble = null; lastUserBubble = null; lastUserText = ""
        var lastReply = ""
        for (i in 0 until arr.length()) {
            val item = arr.opt(i)
            var u = ""
            var rep = ""
            if (item is JSONObject) {
                u = item.optCleanString("user").trim()
                rep = item.optCleanString("reply").trim()
            } else if (item is JSONArray) {
                u = cleanJsonField(item.optString(0, "")).trim()
                rep = cleanJsonField(item.optString(1, "")).trim()
            }
            if (u.isNotEmpty()) {
                lastUserBubble = addBubbleView(u, true, i, u.startsWith("[Stage:"), animateEntry = false)
                lastUserText = u
            }
            if (rep.isNotEmpty()) {
                lastBotBubble = renderBotTurnBubbles(i, rep, animateEntry = false)
                lastReply = rep
            }
        }
        currentTurnCount = arr.length(); sessionActive = arr.length() > 0
        updateStartModeUi()
        if (lastReply.isNotEmpty()) renderTwoPathsChoices(lastReply) else choicesBar.visibility = View.GONE
        scrollToBottomIfUnlocked()
    }

    private fun showScriptsDialog() {
        status.text = "Loading saved scripts & scenarios…"
        Thread {
            val r = api.call("/private/scenarios", "GET", null)
            val arr = r?.optJSONArray("scenarios") ?: JSONArray()
            runOnUiThread {
                if (r == null) {
                    Toast.makeText(this, "Couldn't reach desktop to load saved scripts.", Toast.LENGTH_SHORT).show()
                    status.text = "Couldn't fetch saved scripts."
                } else {
                    status.text = if (arr.length() == 0) "No saved scripts yet — paste or import one." else "Pick a script / scenario."
                }
                val titles = mutableListOf("+ Paste story / scenario", "+ Import file (.txt / .docx)")
                val items = (0 until arr.length()).map { arr.getJSONObject(it) }
                items.forEach { ob ->
                    val tag = if (ob.optString("mode") == "beats") " [beats]" else ""
                    val bg = if (ob.optString("backdrop_uri").isNotEmpty()) " [bg]" else ""
                    titles.add("${ob.optString("title", "Untitled")}$tag$bg")
                }
                AlertDialog.Builder(this).setTitle("Story scripts & scenarios")
                    .setItems(titles.toTypedArray()) { _, which ->
                        when (which) {
                            0 -> promptAddScript("", "")
                            1 -> scriptImporter.launch(arrayOf("*/*"))
                            else -> chooseScriptAction(items[which - 2])
                        }
                    }.setNegativeButton("Close", null).show()
            }
        }.start()
    }

    private fun importScriptFromUri(uri: Uri) {
        Thread {
            val text = try {
                val bytes = contentResolver.openInputStream(uri)?.use { it.readBytes() } ?: ByteArray(0)
                if (bytes.size > 3 && bytes[0] == 0x50.toByte() && bytes[1] == 0x4B.toByte()) docxText(bytes) else bytes.toString(Charsets.UTF_8)
            } catch (_: Exception) { "" }
            runOnUiThread {
                if (text.isBlank()) status.text = "Couldn't read story file." else promptAddScript("Imported story", text.take(12000))
            }
        }.start()
    }

    private fun promptAddScript(defaultTitle: String, defaultBody: String) {
        val titleEt = EditText(this).apply { hint = "Script title"; setText(defaultTitle) }
        val bodyEt = EditText(this).apply { hint = "Paste story text…"; minLines = 5; setText(defaultBody) }
        val chosenBg = arrayOf("")
        val bgBtn = Button(this).apply {
            text = "Attach scene backdrop photo (optional)"; isAllCaps = false
            setOnClickListener { onPicPicked = { p -> chosenBg[0] = p; text = "Scene backdrop linked ✓" }; picPicker.launch("image/*") }
        }
        val box = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(40, 12, 40, 0); addView(titleEt); addView(bgBtn); addView(bodyEt) }
        AlertDialog.Builder(this).setTitle("Save & play story script").setView(box)
            .setPositiveButton("Play (beats)") { _, _ ->
                val t = titleEt.text.toString().trim().ifEmpty { "Script" }; val txt = bodyEt.text.toString().trim()
                if (txt.isEmpty()) {
                    Toast.makeText(this, "Paste or import story text first.", Toast.LENGTH_SHORT).show()
                    return@setPositiveButton
                }
                Thread { api.call("/private/scenarios", "POST", JSONObject().put("title", t).put("text", txt).put("mode", "beats").put("backdrop_uri", chosenBg[0])) }.start()
                startScriptPlayout(t, txt, "beats", chosenBg[0])
            }
            .setNeutralButton("Play (continue)") { _, _ ->
                val t = titleEt.text.toString().trim().ifEmpty { "Script" }; val txt = bodyEt.text.toString().trim()
                if (txt.isEmpty()) {
                    Toast.makeText(this, "Paste or import story text first.", Toast.LENGTH_SHORT).show()
                    return@setNeutralButton
                }
                Thread { api.call("/private/scenarios", "POST", JSONObject().put("title", t).put("text", txt).put("mode", "continue").put("backdrop_uri", chosenBg[0])) }.start()
                startScriptPlayout(t, txt, "continue", chosenBg[0])
            }
            .setNegativeButton("Cancel", null).show()
    }

    private fun chooseScriptAction(item: JSONObject) {
        val title = item.optString("title", "Script"); val text = item.optString("text", ""); val bg = item.optString("backdrop_uri", "")
        AlertDialog.Builder(this).setTitle(title)
            .setItems(arrayOf("Play: Continue from end", "Play: Beat-by-beat", "Delete")) { _, w ->
                when (w) {
                    0 -> startScriptPlayout(title, text, "continue", bg)
                    1 -> startScriptPlayout(title, text, "beats", bg)
                    else -> Thread { api.call("/private/scenarios/delete", "POST", JSONObject().put("title", title)); runOnUiThread { status.text = "Deleted $title." } }.start()
                }
            }.setNegativeButton("Cancel", null).show()
    }

    private fun findMatchedSecondForScript(cur: JSONObject, scriptText: String): JSONObject? {
        if (cur.optJSONObject("second")?.optCleanString("name")?.isNotEmpty() == true) return null
        val curNm = cur.optCleanString("name").trim()
        val low = scriptText.lowercase()
        val arr = personas()
        for (i in 0 until arr.length()) {
            val cand = arr.optJSONObject(i) ?: continue
            val nm = cand.optCleanString("name").trim()
            if (nm.isEmpty() || nm.equals(curNm, ignoreCase = true)) continue
            val first = nm.split(Regex("\\s+")).firstOrNull().orEmpty()
            val matchFull = Regex("\\b" + Regex.escape(nm.lowercase()) + "\\b").containsMatchIn(low)
            val matchFirst = first.length >= 3 && Regex("\\b" + Regex.escape(first.lowercase()) + "\\b").containsMatchIn(low)
            if (matchFull || matchFirst) return cand
        }
        return null
    }

    private fun startScriptPlayout(title: String, text: String, mode: String, backdropPath: String) {
        if (text.isBlank()) {
            Toast.makeText(this, "That scenario has no text yet.", Toast.LENGTH_SHORT).show()
            return
        }
        val p = currentPersona() ?: run { editPersona(-1); return }
        val suggested = findMatchedSecondForScript(p, text)
        if (suggested != null) {
            val sNm = suggested.optCleanString("name")
            AlertDialog.Builder(this)
                .setTitle("Detected $sNm in \"$title\"")
                .setMessage("Link $sNm from your roster as 2nd girl for this story?")
                .setPositiveButton("Link $sNm & Start") { _, _ ->
                    val linked = JSONObject(p.toString()).put("second", JSONObject()
                        .put("name", sNm)
                        .put("preset", suggested.optCleanString("preset", "Flirty"))
                        .put("description", suggested.optCleanString("verbal_tics"))
                        .put("character", suggested.optJSONObject("character") ?: JSONObject())
                        .put("pics", suggested.optJSONArray("pics") ?: JSONArray())
                        .put("picture", suggested.optCleanString("picture")))
                    val list = personas(); val idx = selected().coerceAtLeast(0)
                    if (idx in 0 until list.length()) { list.put(idx, linked); savePersonasArray(list); refreshPersonas(idx) }
                    runScriptStart(title, text, mode, backdropPath, linked)
                }
                .setNegativeButton("Just ${p.optCleanString("name")}") { _, _ ->
                    runScriptStart(title, text, mode, backdropPath, p)
                }.show()
            return
        }
        runScriptStart(title, text, mode, backdropPath, p)
    }

    private fun runScriptStart(title: String, text: String, mode: String, backdropPath: String, p: JSONObject) {
        if (backdropPath.isNotEmpty() && File(backdropPath).exists()) {
            if (PrivateMediaHelper.bindImageOrGif(ambientBackdrop, backdropPath, animate = true)) {
                ambientBackdrop.alpha = backdropAlpha(); ambientBackdrop.visibility = View.VISIBLE
            }
        }
        status.text = "Loading \"$title\"…"
        Thread {
            val r = api.call("/private/script/start", "POST", JSONObject().put("title", title).put("text", text).put("mode", mode).put("persona", buildPersona(p)))
            runOnUiThread {
                if (r?.optBoolean("ok") != true) {
                    val msg = r?.optCleanString("error")?.ifEmpty { "Couldn't start \"$title\"." } ?: "Couldn't reach desktop to load \"$title\"."
                    Toast.makeText(this, msg, Toast.LENGTH_SHORT).show()
                    status.text = msg
                    return@runOnUiThread
                }
                transcript.removeAllViews(); lastBotBubble = null; lastUserBubble = null; currentTurnCount = 0; sessionActive = false; openerAttemptedForSession = false
                applySessionMeta(r); updateStartModeUi(); refreshHudTextOnly(); status.text = "Loaded \"$title\"."; openScene(force = true)
            }
        }.start()
    }

    private fun selectPersonaForSaved(savedPersona: JSONObject?, overridePersona: JSONObject?): JSONObject {
        val target = overridePersona ?: savedPersona
        val targetName = target?.optCleanString("name", "")?.trim().orEmpty()
        val list = personas()
        var matchIdx = -1
        if (targetName.isNotEmpty()) {
            for (i in 0 until list.length()) {
                if (list.optJSONObject(i)?.optCleanString("name", "")?.trim().equals(targetName, ignoreCase = true) == true) {
                    matchIdx = i
                    break
                }
            }
        }
        if (matchIdx >= 0 && matchIdx != selected()) {
            store.edit().putInt("selected", matchIdx).apply()
            refreshPersonas(matchIdx)
            restoreDraftFor(matchIdx)
        }
        return currentPersona() ?: target ?: JSONObject()
    }

    private fun saveStory() {
        val localTurns = extractTranscriptTurns()
        val curPersona = currentPersona() ?: JSONObject()
        val pName = curPersona.optCleanString("name", "")
        val pIdx = selected()
        val sceneSnap = currentSceneState
        val moodSnap = currentMood
        val tensionSnap = currentTension
        val wantSnap = currentWant
        val ambientSnap = currentAmbient
        val arcSnap = currentArc
        val chipsSnap = JSONArray(currentChips)
        val metaSnap = try { JSONObject(lastMetaJson.toString()) } catch (_: Exception) { JSONObject() }

        val t = EditText(this).apply {
            hint = "Story title"
            if (currentSavedTitle.isNotEmpty()) {
                setText(currentSavedTitle)
                setSelection(currentSavedTitle.length)
            }
        }
        val tagsEt = EditText(this).apply { hint = "Tags (comma-separated, optional)" }
        val passEt = EditText(this).apply {
            hint = "Optional passphrase to seal this story (leave blank for standard)"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
        }
        val box = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(40, 12, 40, 0); addView(t); addView(tagsEt); addView(passEt) }
        AlertDialog.Builder(this).setTitle("Save story").setView(box)
            .setPositiveButton("Save") { _, _ ->
                val title = t.text.toString().trim(); if (title.isEmpty()) return@setPositiveButton
                val tags = tagsEt.text.toString().split(",").map { it.trim() }.filter { it.isNotEmpty() }
                val pw = passEt.text.toString()

                if (localTurns.length() > 0) {
                    val appRecord = JSONObject().apply {
                        put("title", title)
                        put("persona_name", pName)
                        put("persona_index", pIdx)
                        put("persona", curPersona)
                        put("turns", localTurns)
                        put("scene_state", sceneSnap)
                        put("mood", moodSnap)
                        put("tension", tensionSnap)
                        put("want", wantSnap)
                        put("ambient", ambientSnap)
                        put("arc", arcSnap)
                        put("chips", chipsSnap)
                        put("tags", JSONArray(tags))
                        put("meta", metaSnap)
                        put("saved_at", System.currentTimeMillis())
                    }
                    PrivateCryptoVault.saveAppConversation(store, appRecord, pw)
                    currentSavedTitle = title
                    saveActiveSessionMirror()
                    status.text = if (pw.isNotEmpty()) "Sealed \"$title\" on phone." else "Saved \"$title\" on phone."
                }

                Thread {
                    val req = JSONObject().put("title", title).put("tags", JSONArray(tags))
                    if (pw.isNotEmpty()) req.put("story_pass", pw)
                    var r = api.call("/private/save", "POST", req)
                    if (r?.optBoolean("ok") != true && localTurns.length() > 0) {
                        val restoreReq = JSONObject().apply {
                            put("turns", localTurns)
                            put("persona", buildPersona(curPersona))
                            put("scene_state", sceneSnap)
                            put("mood", moodSnap)
                            metaSnap.optJSONObject("inner_state")?.let { put("inner_state", it) }
                            put("chips", chipsSnap)
                            put("ambient", ambientSnap)
                            put("arc", arcSnap)
                            if (metaSnap.has("compacted_summary")) put("compacted_summary", metaSnap.optCleanString("compacted_summary"))
                            metaSnap.optJSONArray("chapters")?.let { put("chapters", it) }
                            if (metaSnap.has("wardrobe_1")) put("wardrobe_1", metaSnap.optCleanString("wardrobe_1"))
                            if (metaSnap.has("wardrobe_2")) put("wardrobe_2", metaSnap.optCleanString("wardrobe_2"))
                            if (metaSnap.has("wardrobe_3")) put("wardrobe_3", metaSnap.optCleanString("wardrobe_3"))
                            if (metaSnap.has("cast2_active")) put("cast2_active", metaSnap.optBoolean("cast2_active", false))
                        }
                        val restored = api.call("/private/restore_turns", "POST", restoreReq)
                        if (restored?.optBoolean("ok") == true) {
                            r = api.call("/private/save", "POST", req)
                        }
                    }
                    runOnUiThread {
                        if (r?.optBoolean("ok") == true) {
                            status.text = if (pw.isNotEmpty()) "Sealed \"$title\" with passphrase." else "Saved \"$title\"."
                        } else if (localTurns.length() > 0) {
                            status.text = if (pw.isNotEmpty()) "Sealed \"$title\" on phone." else "Saved \"$title\" on phone."
                        } else {
                            status.text = "Nothing to save yet."
                        }
                    }
                }.start()
            }.setNegativeButton("Cancel", null).show()
    }

    private fun openSavedBrowser() {
        vaultMgr.openSavedBrowser(
            personas(),
            onResume = { title, storyPass, overridePersona, localId ->
                status.text = "Resuming \"$title\"…"
                val localLoaded = if (localId == "__server__") {
                    PrivateCryptoVault.LoadedAppConversation(PrivateCryptoVault.LoadStatus.NOT_FOUND)
                } else {
                    val localKey = localId.ifEmpty { title }
                    PrivateCryptoVault.loadAppConversation(
                        store,
                        localKey,
                        storyPass,
                        currentPersona()?.optCleanString("name").orEmpty()
                    )
                }
                if (localLoaded.status == PrivateCryptoVault.LoadStatus.PASSPHRASE_REQUIRED ||
                    localLoaded.status == PrivateCryptoVault.LoadStatus.WRONG_PASSPHRASE
                ) {
                    val msg = "Wrong passphrase for \"$title\"."
                    Toast.makeText(this, msg, Toast.LENGTH_SHORT).show()
                    status.text = msg
                    return@openSavedBrowser
                }
                val localRec = localLoaded.record
                if (localRec != null) {
                    val savedPersona = localRec.optJSONObject("persona")
                    val activePersona = selectPersonaForSaved(savedPersona, overridePersona)
                    val turnsArr = localRec.optJSONArray("turns") ?: JSONArray()
                    val recMeta = localRec.optJSONObject("meta") ?: JSONObject()

                    currentSceneState = localRec.optCleanString("scene_state", "")
                    currentMood = localRec.optCleanString("mood", "")
                    currentTension = localRec.optCleanString("tension", "")
                    currentWant = localRec.optCleanString("want", "")
                    currentAmbient = localRec.optCleanString("ambient", "")
                    currentArc = localRec.optCleanString("arc", "")
                    currentContradiction = ""
                    currentTimerLabel = ""
                    currentConstraintWarn = ""
                    lastMetaJson = recMeta
                    val chipsArr = localRec.optJSONArray("chips")
                    val parsedChips = ArrayList<String>()
                    if (chipsArr != null) {
                        for (ci in 0 until chipsArr.length()) {
                            chipsArr.optString(ci, "").trim().takeIf { it.isNotEmpty() }?.let(parsedChips::add)
                        }
                    }
                    currentChips = parsedChips.take(3)

                    populateTranscriptFromArray(turnsArr)
                    updateMoodUi(currentMood, currentTension)
                    applyAccent(activePersona, pulse = false)
                    sceneBadge.visibility = if (sessionActive || currentSceneState.isNotEmpty() || currentArc.isNotEmpty()) View.VISIBLE else View.GONE
                    renderChips(); renderThumbBar(); refreshHudTextOnly()

                    currentSavedTitle = localRec.optCleanString("title", title)
                    if (turnsArr.length() == 0) {
                        openerAttemptedForSession = false
                        pendingServerMirrorRestore = false
                        openScene(force = true)
                        return@openSavedBrowser
                    }
                    openerAttemptedForSession = true
                    saveActiveSessionMirror()
                    pendingServerMirrorRestore = true
                    status.text = "Loaded \"$currentSavedTitle\" (${turnsArr.length()} exchanges) — syncing…"

                    val restoreBody = JSONObject().apply {
                        put("turns", turnsArr)
                        put("persona", buildPersona(activePersona))
                        put("scene_state", currentSceneState)
                        put("mood", currentMood)
                        recMeta.optJSONObject("inner_state")?.let { put("inner_state", it) }
                        put("chips", JSONArray(currentChips))
                        put("ambient", currentAmbient)
                        put("arc", currentArc)
                        if (recMeta.has("compacted_summary")) put("compacted_summary", recMeta.optCleanString("compacted_summary"))
                        recMeta.optJSONArray("chapters")?.let { put("chapters", it) }
                        if (recMeta.has("wardrobe_1")) put("wardrobe_1", recMeta.optCleanString("wardrobe_1"))
                        if (recMeta.has("wardrobe_2")) put("wardrobe_2", recMeta.optCleanString("wardrobe_2"))
                        if (recMeta.has("wardrobe_3")) put("wardrobe_3", recMeta.optCleanString("wardrobe_3"))
                        if (recMeta.has("cast2_active")) put("cast2_active", recMeta.optBoolean("cast2_active", false))
                    }
                    Thread {
                        val res = api.call("/private/restore_turns", "POST", restoreBody)
                        runOnUiThread {
                            if (isFinishing || isDestroyed) return@runOnUiThread
                            if (res?.optBoolean("ok") == true) {
                                pendingServerMirrorRestore = false
                                applySessionMeta(res)
                                refreshHudTextOnly()
                                scheduleIdleNudge()
                                status.text = "Resumed \"$currentSavedTitle\" (${turnsArr.length()} exchanges)."
                            } else {
                                pendingServerMirrorRestore = true
                                status.text = "Loaded \"$currentSavedTitle\" on phone (${turnsArr.length()} exchanges) — ready to continue."
                            }
                        }
                    }.start()
                    return@openSavedBrowser
                }

                Thread {
                    val body = JSONObject().put("title", title)
                    if (storyPass.isNotEmpty()) body.put("story_pass", storyPass)
                    if (overridePersona != null) body.put("override_persona", buildPersona(overridePersona))
                    val r = api.call("/private/resume", "POST", body)
                    runOnUiThread {
                        if (r?.optBoolean("ok") != true) {
                            val msg = r?.optCleanString("error")?.ifEmpty { "Couldn't resume \"$title\"." } ?: "Couldn't reach desktop to resume \"$title\"."
                            Toast.makeText(this, msg, Toast.LENGTH_SHORT).show()
                            status.text = msg
                            return@runOnUiThread
                        }
                        selectPersonaForSaved(r.optJSONObject("persona"), overridePersona)
                        val arr = r.optJSONArray("turns") ?: JSONArray()
                        populateTranscriptFromArray(arr)
                        applySessionMeta(r); updateStartModeUi(); refreshHudTextOnly(); renderThumbBar()
                        currentSavedTitle = r.optCleanString("title", title)
                        pendingServerMirrorRestore = false
                        status.text = "Resumed \"$currentSavedTitle\"."
                        if (arr.length() == 0) {
                            openerAttemptedForSession = false
                            openScene(force = true)
                        } else {
                            openerAttemptedForSession = true
                            saveActiveSessionMirror()
                            scheduleIdleNudge()
                        }
                    }
                }.start()
            },
            onExportFile = { _, filename, bytes ->
                pendingExportBytes = bytes
                docExporter.launch(filename)
            },
            onStatus = { status.text = it }
        )
    }

    private fun bookmarks(): JSONArray = try {
        JSONArray(PrivateCryptoVault.getProtectedString(store, "bookmarks", "[]"))
    } catch (_: Exception) { JSONArray() }

    private fun addBookmark(text: String) {
        val clean = text.trim(); if (clean.isEmpty()) return
        val pName = currentPersona()?.optString("name", "Her").orEmpty().ifEmpty { "Her" }
        val arr = bookmarks()
        arr.put(JSONObject().put("persona", pName).put("text", clean).put("ts", System.currentTimeMillis()))
        PrivateCryptoVault.putProtectedString(store, "bookmarks", arr.toString())
        status.text = "Bookmarked moment."
    }

    private fun showBookmarksDialog() {
        val arr = bookmarks()
        if (arr.length() == 0) { status.text = "No bookmarks yet — long-press a bubble to star it."; return }
        val items = (arr.length() - 1 downTo 0).map { arr.getJSONObject(it) }
        val labels = items.map { "${it.optString("persona")}: ${it.optString("text").replace("\n", " ").take(64)}" }.toTypedArray()
        AlertDialog.Builder(this).setTitle("Bookmarked moments").setItems(labels) { _, w ->
            val ob = items[w]
            AlertDialog.Builder(this).setTitle(ob.optString("persona")).setMessage(ob.optString("text"))
                .setPositiveButton("Copy (30s auto-wipe)") { _, _ -> PrivateCryptoVault.copyWithAutoClear(this, "Bookmark", ob.optString("text")) }
                .setNegativeButton("Close", null).show()
        }.setNegativeButton("Close", null).show()
    }

    // ---------------------------------------------------------- Lock, Decoy PIN & Vault Backup (#31-40)

    private fun hasLockPin(): Boolean = !store.getString("lock_pin_hash", null).isNullOrEmpty()

    private fun lockNow(promptImmediately: Boolean = false) {
        if (!hasLockPin()) { openSecurityMenu(); return }
        if (::galleryOverlay.isInitialized) galleryOverlay.close()
        isLocked = true
        decoyOverlay.visibility = View.GONE
        lockOverlay.visibility = View.VISIBLE
        cancelIdleNudge()
        if (promptImmediately) promptUnlock()
    }

    private fun unlockSuccess() {
        isLocked = false
        PrivateCryptoVault.clearPinFailures(store)
        decoyOverlay.visibility = View.GONE
        lockOverlay.visibility = View.GONE
        scheduleIdleNudge()
        if (!isStreaming && !pendingServerMirrorRestore && api.hasServerConfig()) {
            syncMissingTurnsFromServer()
        }
    }

    private fun promptUnlock() {
        val remMs = PrivateCryptoVault.remainingLockoutMs(store)
        if (remMs > 0L) {
            status.text = "Too many wrong PINs — wait ${(remMs / 1000L) + 1}s."
            promptPinEntry()
            return
        }
        if (Build.VERSION.SDK_INT >= 28 && store.getBoolean("lock_biometric", true)) {
            try {
                val bp = BiometricPrompt.Builder(this).setTitle("Unlock Private space")
                    .setNegativeButton("Use PIN", mainExecutor) { _, _ -> promptPinEntry() }.build()
                bp.authenticate(CancellationSignal(), mainExecutor, object : BiometricPrompt.AuthenticationCallback() {
                    override fun onAuthenticationSucceeded(result: BiometricPrompt.AuthenticationResult?) { runOnUiThread { unlockSuccess() } }
                    override fun onAuthenticationError(code: Int, err: CharSequence?) { runOnUiThread { promptPinEntry() } }
                })
                return
            } catch (_: Exception) {}
        }
        promptPinEntry()
    }

    private fun promptPinEntry() {
        val remMs = PrivateCryptoVault.remainingLockoutMs(store)
        val hintText = if (remMs > 0L) "Locked (${(remMs / 1000L) + 1}s remaining)" else "Enter Private PIN"
        val et = EditText(this).apply { hint = hintText; inputType = InputType.TYPE_CLASS_NUMBER or InputType.TYPE_NUMBER_VARIATION_PASSWORD }
        AlertDialog.Builder(this).setTitle("Unlock Private space").setView(et)
            .setPositiveButton("Unlock") { _, _ ->
                val raw = et.text.toString().trim()
                val storedPin = store.getString("lock_pin_hash", "")
                val decoyHash = store.getString("decoy_pin_hash", "")
                if (PrivateCryptoVault.isWipePin(store, raw)) {
                    PrivateCryptoVault.wipeAllLocalData(this, store)
                    Thread { api.call("/private/end", "POST", JSONObject().put("hard_forget", true)) }.start()
                    finish()
                    return@setPositiveButton
                }
                if (PrivateCryptoVault.matchesPin(raw, decoyHash)) {
                    // Decoy PIN opens harmless Notes scratchpad (#32)
                    PrivateCryptoVault.recordUnlockAttempt(store, "Decoy", true)
                    PrivateCryptoVault.clearPinFailures(store)
                    lockOverlay.visibility = View.GONE
                    decoyOverlay.visibility = View.VISIBLE
                } else if (PrivateCryptoVault.matchesPin(raw, storedPin)) {
                    val dualHash = store.getString("dual_unlock_word", null)
                    if (!dualHash.isNullOrEmpty()) {
                        val wet = EditText(this).apply { hint = "Second-factor word"; inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD }
                        AlertDialog.Builder(this).setTitle("Enter unlock word").setView(wet)
                            .setPositiveButton("Verify") { _, _ ->
                                if (PrivateCryptoVault.matchesPin(wet.text.toString(), dualHash)) {
                                    PrivateCryptoVault.recordUnlockAttempt(store, "PIN+Word", true)
                                    unlockSuccess()
                                } else {
                                    PrivateCryptoVault.recordUnlockAttempt(store, "PIN+Word", false)
                                    PrivateCryptoVault.recordPinFailure(store)
                                    promptPinEntry()
                                }
                            }
                            .setNegativeButton("Cancel") { _, _ -> promptPinEntry() }
                            .setCancelable(false).show()
                    } else {
                        PrivateCryptoVault.recordUnlockAttempt(store, "PIN", true)
                        unlockSuccess()
                    }
                } else if (PrivateCryptoVault.remainingLockoutMs(store) > 0L) {
                    promptPinEntry()
                } else {
                    PrivateCryptoVault.recordUnlockAttempt(store, "PIN", false)
                    val res = PrivateCryptoVault.recordPinFailure(store)
                    status.text = if (res.triggeredLockout) "Wrong PIN (${res.failedCount} tries) — cooldown ${res.lockedRemainingMs / 1000L}s." else "Wrong PIN."
                    promptPinEntry()
                }
            }
            .setNegativeButton("Leave") { _, _ -> finish() }
            .setCancelable(false).show()
    }

    private fun promptExportVault() {
        val et = EditText(this).apply { hint = "Backup passphrase (6+ chars)"; inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD }
        AlertDialog.Builder(this).setTitle("Encrypt phone vault").setView(et)
            .setPositiveButton("Export") { _, _ ->
                val pass = et.text.toString()
                if (pass.length < 6) { status.text = "Use 6+ characters."; return@setPositiveButton }
                val plain = JSONObject().put("personas", personas()).put("bookmarks", bookmarks())
                    .put("quick_actions", JSONArray(quickActions())).toString()
                pendingVaultExport = PrivateCryptoVault.encryptVaultBlob(pass, plain)
                vaultExporter.launch("magic-private-vault.json")
            }.setNegativeButton("Cancel", null).show()
    }

    private fun promptRestoreVault(uri: Uri) {
        val et = EditText(this).apply { hint = "Backup passphrase"; inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD }
        AlertDialog.Builder(this).setTitle("Restore encrypted vault").setView(et)
            .setPositiveButton("Decrypt") { _, _ ->
                try {
                    val env = JSONObject(contentResolver.openInputStream(uri)?.bufferedReader()?.readText().orEmpty())
                    val data = JSONObject(PrivateCryptoVault.decryptVaultBlob(et.text.toString(), env.getString("salt"), env.getString("iv"), env.getString("ct")))
                    data.optJSONArray("personas")?.let { savePersonasArray(it) }
                    data.optJSONArray("bookmarks")?.let { PrivateCryptoVault.putProtectedString(store, "bookmarks", it.toString()) }
                    data.optJSONArray("quick_actions")?.let { store.edit().putString("quick_actions", it.toString()).apply() }
                    refreshPersonas(0); renderThumbBar(); renderChips(); status.text = "Vault restored cleanly."
                } catch (_: Exception) { status.text = "Wrong passphrase or corrupt backup." }
            }.setNegativeButton("Cancel", null).show()
    }

    // ---------------------------------------------------------- Session Send / Open / Nudge / End (#89, #96)

    private fun updateStartModeUi() {
        val sheFirst = store.getBoolean("she_starts_first", true)
        startModeBtn.text = if (sheFirst) "Start: She first" else "Start: You first"
        emptyStarterBar.visibility = if (transcript.childCount == 0) View.VISIBLE else View.GONE
    }

    private fun idleNudgeDelayMs(): Long = store.getLong("idle_nudge_ms", 75_000L)
    private fun maxIdleNudges(): Int = if (currentPersona()?.optJSONObject("second") != null) 12 else 2
    private fun updateNudgeBadge() {
        val sec = (idleNudgeDelayMs() / 1000L).toInt()
        nudgeBadge.text = if (sec <= 0) "Nudge: Off" else "Nudge: ${sec}s"
    }
    private fun pickIdleNudgeDelay() {
        val opts = arrayOf("Off", "15s", "30s", "75s", "150s"); val vals = longArrayOf(0L, 15_000L, 30_000L, 75_000L, 150_000L)
        AlertDialog.Builder(this).setTitle("Unprompted idle nudge").setItems(opts) { _, w ->
            store.edit().putLong("idle_nudge_ms", vals[w]).apply(); updateNudgeBadge()
            if (vals[w] == 0L) cancelIdleNudge() else scheduleIdleNudge()
        }.show()
    }
    private fun cancelIdleNudge() { mainHandler.removeCallbacks(idleRunnable) }
    private fun scheduleIdleNudge() {
        cancelIdleNudge()
        val delay = idleNudgeDelayMs()
        if (delay <= 0L || !sessionActive || isStreaming || isLocked || unansweredNudges >= maxIdleNudges() || personas().length() == 0) return
        mainHandler.postDelayed(idleRunnable, delay)
    }

    private fun openScene(force: Boolean = false) {
        val lastIdx = selected()
        val lastList = personas()
        if (lastIdx in 0 until lastList.length()) {
            val lp = lastList.getJSONObject(lastIdx)
            store.edit().putString("last_girl", lp.optString("name")).apply()
            lp.put("last_used", System.currentTimeMillis())
            savePersonasArray(lastList)
        }
        if (!force && !store.getBoolean("she_starts_first", true)) return
        if (openerAttemptedForSession && !force) return
        if (force && isStreaming) {
            activeStreamControl?.cancel()
            activeStreamControl = null
            isStreaming = false
            send.text = "\u27a4"
        }
        if (isStreaming || (!force && (sessionActive || transcript.childCount > 0))) return
        val p = currentPersona() ?: run {
            Toast.makeText(this, "Create or select a persona first.", Toast.LENGTH_SHORT).show()
            return
        }
        openerAttemptedForSession = true
        emptyStarterBar.visibility = View.GONE
        val body = JSONObject().put("persona", buildPersona(p)).put("unfiltered", p.optBoolean("unfiltered")).put("force", force)
        val b = addBubbleView("\u2026", false, turnIndex = currentTurnCount)
        status.text = "Starting scene\u2026"
        streamReply("/private/open/stream", body, b, "") {
            transcript.removeView(b); lastBotBubble = null; openerAttemptedForSession = false; updateStartModeUi()
        }
    }

    private fun triggerIdleNudge() {
        if (!sessionActive || isStreaming || isLocked || unansweredNudges >= maxIdleNudges()) return
        val p = currentPersona() ?: return
        val b = addBubbleView("\u2026", false, turnIndex = currentTurnCount)
        val body = JSONObject().put("persona", buildPersona(p)).put("unfiltered", p.optBoolean("unfiltered"))
        streamReply("/private/nudge/stream", body, b, "") {
            transcript.removeView(b)
            unansweredNudges++
        }
    }

    private fun summon() {
        val cur = currentPersona()
        val sec = cur?.optJSONObject("second")?.optString("name")?.trim() ?: ""
        if (sec.isEmpty()) { status.text = "Set up a second girl in Edit first."; return }
        if (isStreaming) return
        if (cur?.optBoolean("second_waits", false) == true && !lastMetaJson.optBoolean("cast2_active", false)) {
            lastMetaJson.put("cast2_active", true)
        }
        sendMessageText("Bring $sec into the scene now.")
    }

    private fun sendMessage() {
        val msg = input.text.toString().trim(); if (msg.isEmpty() || isStreaming) return
        input.setText(""); store.edit().remove("draft_${selected()}").apply()
        sendMessageText(msg)
    }

    private fun retryQueuedMessage() {
        val queued = queuedOfflineMsg ?: return
        val queuedId = queuedOfflineMsgId
        queuedOfflineMsg = null
        queuedOfflineMsgId = null
        retryBar.visibility = View.GONE
        sendMessageText(queued, reuseMsgId = queuedId)
    }

    private val privateClearRegex = Regex(
        """^(?:/?(?:chat\s+)?)?(?:clear|clear\s+(?:the\s+|this\s+|our\s+|all\s+)?(?:chat|conversation|history|screen|messages?|scene)|start\s+(?:fresh|over)|wipe\s+(?:the\s+|this\s+|our\s+)?(?:chat|conversation|history|screen|messages?|scene)|reset\s+(?:the\s+|this\s+)?(?:chat|conversation|screen|scene))[.!?\s]*$""",
        RegexOption.IGNORE_CASE
    )

    private fun canReuseLastUserBubble(displayMsg: String): Boolean {
        val uBubble = lastUserBubble ?: return false
        val uIdx = transcript.indexOfChild(uBubble)
        if (uIdx < 0) return false
        val meta = uBubble.tag as? BubbleMeta ?: return false
        if (!meta.isUser || meta.rawText != displayMsg) return false
        for (i in uIdx + 1 until transcript.childCount) {
            val bm = (transcript.getChildAt(i) as? TextView)?.tag as? BubbleMeta
            if (bm != null) return false
        }
        return true
    }

    private fun sendMessageText(msg: String, reuseMsgId: String? = null) {
        if (isStreaming) return
        if (privateClearRegex.matches(msg.trim())) {
            endSession()
            return
        }
        val p = currentPersona() ?: run { editPersona(-1); return }
        unansweredNudges = 0; cancelIdleNudge(); retryBar.visibility = View.GONE
        val isStage = msg.startsWith("/cue ", ignoreCase = true)
        val displayMsg = if (isStage) "[Stage: ${msg.drop(5).trim()}]" else msg
        val turnIdx: Int
        if (reuseMsgId != null && canReuseLastUserBubble(displayMsg)) {
            turnIdx = (lastUserBubble?.tag as? BubbleMeta)?.turnIndex ?: currentTurnCount
        } else {
            turnIdx = currentTurnCount
            lastUserText = displayMsg
            lastUserBubble = addBubbleView(displayMsg, true, turnIndex = turnIdx, stageNote = isStage)
        }
        choicesBar.visibility = View.GONE
        updateStartModeUi()
        val b = addBubbleView("\u2026", false, turnIndex = turnIdx)
        val pKey = "stat_runs_${p.optString("name").trim().lowercase()}"
        store.edit().putInt(pKey, store.getInt(pKey, 0) + 1).apply()
        val msgId = reuseMsgId?.takeIf { it.isNotEmpty() } ?: api.newMsgId()
        val body = JSONObject().put("message", msg).put("msg_id", msgId)
            .put("persona", buildPersona(p)).put("unfiltered", p.optBoolean("unfiltered"))
        status.text = "Thinking\u2026"
        streamReply("/private/chat/stream", body, b, "") {
            transcript.removeView(b)
            queuedOfflineMsg = msg
            queuedOfflineMsgId = msgId
            retryLabel.text = "Network hiccup — queued \"${msg.take(28)}\""
            retryBar.visibility = View.VISIBLE
            pingServerHealth(toastFeedback = false)
        }
    }

    private fun endSession() {
        if (::galleryOverlay.isInitialized) galleryOverlay.close()
        cancelIdleNudge(); activeStreamControl?.cancel()
        pendingServerMirrorRestore = false
        queuedOfflineMsg = null
        queuedOfflineMsgId = null
        currentSavedTitle = ""
        PrivateCryptoVault.clearMirrorSession(store)
        val paranoid = store.getBoolean("paranoid_mode", false)
        Thread {
            val r = api.call("/private/end", "POST", if (paranoid) JSONObject().put("hard_forget", true) else null)
            runOnUiThread {
                transcript.removeAllViews(); lastBotBubble = null; lastUserBubble = null; lastUserText = ""
                choicesBar.visibility = View.GONE
                currentMood = ""; currentTension = ""; currentWant = ""; currentSceneState = ""; currentAmbient = ""; currentArc = ""
                currentContradiction = ""; currentTimerLabel = ""; currentHistoryPct = 0; currentConstraintWarn = ""
                currentChips = emptyList(); currentBranchesCount = 0; currentBranchesList = JSONArray()
                scriptIdx = 0; scriptTotal = 0; currentTurnCount = 0; sessionActive = false; openerAttemptedForSession = false
                sceneBadge.visibility = View.GONE; retryBar.visibility = View.GONE
                updateMoodUi("", "")
                updateStartModeUi(); renderThumbBar(); renderChips()
                val st = r?.optJSONObject("stats")
                status.text = if (st != null) {
                    "Wiped (${st.optInt("turns")} turns · peak: ${st.optString("peak_tension").ifEmpty { "-" }} · ${st.optInt("duration_sec")}s)."
                } else "All wiped — server + screen."
            }
        }.start()
    }

    private fun checkStatus() {
        Thread {
            val r = api.call("/private/history", "GET", null)
            runOnUiThread {
                if (isFinishing || isDestroyed) return@runOnUiThread
                val active = r?.optBoolean("active") == true
                val turnsArr = r?.optJSONArray("history")
                if (active && turnsArr != null && turnsArr.length() > 0 && transcript.childCount == 0) {
                    populateTranscriptFromArray(turnsArr)
                    sessionActive = true; openerAttemptedForSession = true
                    applySessionMeta(r); refreshHudTextOnly(); updateStartModeUi(); scheduleIdleNudge()
                    return@runOnUiThread
                }
                if (active) { sessionActive = true; applySessionMeta(r); refreshHudTextOnly(); updateStartModeUi(); scheduleIdleNudge() }
                else {
                    val mirror = PrivateCryptoVault.loadMirrorSession(store)
                    if (mirror != null && transcript.childCount == 0 && !store.getBoolean("paranoid_mode", false)) {
                        AlertDialog.Builder(this@PrivateChatActivity)
                            .setTitle("Recover interrupted session?")
                            .setMessage("Found an encrypted phone backup of your last active scene. Restore it to PC RAM?")
                            .setPositiveButton("Restore") { _, _ ->
                                val mirrorTurns = try { JSONArray(mirror.optString("turns", "[]")) } catch (_: Exception) { JSONArray() }
                                val mirrorPersona = try { JSONObject(mirror.optString("persona", "{}")) } catch (_: Exception) { JSONObject() }
                                val mirrorScene = mirror.optString("scene_state", "")
                                val mirrorMood = mirror.optString("mood", "")
                                selectPersonaForSaved(mirrorPersona, null)
                                currentSceneState = mirrorScene
                                currentMood = mirrorMood
                                populateTranscriptFromArray(mirrorTurns)
                                openerAttemptedForSession = mirrorTurns.length() > 0
                                pendingServerMirrorRestore = mirrorTurns.length() > 0
                                updateMoodUi(currentMood, currentTension)
                                refreshHudTextOnly(); updateStartModeUi()
                                Thread {
                                    val req = JSONObject()
                                        .put("turns", mirrorTurns)
                                        .put("persona", mirrorPersona)
                                        .put("scene_state", mirrorScene)
                                        .put("mood", mirrorMood)
                                    val res = api.call("/private/restore_turns", "POST", req)
                                    runOnUiThread {
                                        if (isFinishing || isDestroyed) return@runOnUiThread
                                        if (res?.optBoolean("ok") == true) {
                                            pendingServerMirrorRestore = false
                                            applySessionMeta(res); refreshHudTextOnly(); updateStartModeUi()
                                            status.text = "Restored session from phone mirror."
                                        } else {
                                            status.text = "Restored session on phone — will sync to desktop on next message."
                                        }
                                    }
                                }.start()
                            }
                            .setNegativeButton("Discard") { _, _ ->
                                PrivateCryptoVault.clearMirrorSession(store)
                                if (personas().length() > 0) {
                                    updateStartModeUi()
                                    if (!openerAttemptedForSession && store.getBoolean("she_starts_first", true)) openScene()
                                    else triggerSilentWarmup()
                                }
                            }.show()
                    } else if (personas().length() > 0) {
                        updateStartModeUi()
                        if (!openerAttemptedForSession && store.getBoolean("she_starts_first", true)) openScene()
                        else triggerSilentWarmup()
                    } else {
                        triggerSilentWarmup()
                    }
                }
            }
        }.start()
    }

    fun showToast(msg: String) {
        status.text = msg
    }

    private fun renderTwoPathsChoices(rawReply: String) {
        choicesBar.removeAllViews()
        val (_, pair) = PrivateBubbleFormatter.extractTwoPaths(rawReply)
        if (pair == null) {
            choicesBar.visibility = View.GONE
            return
        }
        val d = resources.displayMetrics.density
        listOf(pair.first, pair.second).forEach { opt ->
            val btn = Button(this).apply {
                text = opt; isAllCaps = false; textSize = 11.5f
                setBackgroundResource(R.drawable.bg_pill_p)
                setTextColor(getColor(R.color.pv_accent))
                setOnClickListener {
                    choicesBar.visibility = View.GONE
                    sendMessageText(opt)
                }
            }
            choicesBar.addView(btn, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply { rightMargin = (6 * d).toInt() })
        }
        choicesBar.visibility = View.VISIBLE
    }

    private fun extractTranscriptTurns(maxTurnExclusive: Int = Int.MAX_VALUE): JSONArray {
        val pairs = ArrayList<JSONObject>()
        var pendingUser = ""
        val seenBotTurns = HashSet<Int>()
        for (i in 0 until transcript.childCount) {
            val tv = transcript.getChildAt(i) as? TextView ?: continue
            val m = tv.tag as? BubbleMeta ?: continue
            if (m.turnIndex >= maxTurnExclusive) continue
            if (m.isUser) {
                if (pendingUser.isNotEmpty()) {
                    pairs.add(JSONObject().put("user", pendingUser).put("reply", ""))
                }
                pendingUser = m.rawText
            } else {
                if (m.rawText == "\u2026" || m.rawText.isBlank()) continue
                if (m.turnIndex >= 0 && !seenBotTurns.add(m.turnIndex)) continue
                pairs.add(JSONObject().put("user", pendingUser).put("reply", m.rawText))
                pendingUser = ""
            }
        }
        if (pendingUser.isNotEmpty()) {
            pairs.add(JSONObject().put("user", pendingUser).put("reply", ""))
        }
        return JSONArray(pairs)
    }

    private fun buildMirrorRestorePayload(maxTurnExclusive: Int = Int.MAX_VALUE): JSONObject {
        val p = currentPersona() ?: JSONObject()
        return JSONObject().apply {
            put("turns", extractTranscriptTurns(maxTurnExclusive))
            put("persona", buildPersona(p))
            put("scene_state", currentSceneState)
            put("mood", currentMood)
            lastMetaJson.optJSONObject("inner_state")?.let { put("inner_state", it) }
            put("chips", JSONArray(currentChips))
            put("ambient", currentAmbient)
            put("arc", currentArc)
            if (lastMetaJson.has("compacted_summary")) put("compacted_summary", lastMetaJson.optCleanString("compacted_summary"))
            lastMetaJson.optJSONArray("chapters")?.let { put("chapters", it) }
            if (lastMetaJson.has("wardrobe_1")) put("wardrobe_1", lastMetaJson.optCleanString("wardrobe_1"))
            if (lastMetaJson.has("wardrobe_2")) put("wardrobe_2", lastMetaJson.optCleanString("wardrobe_2"))
            if (lastMetaJson.has("wardrobe_3")) put("wardrobe_3", lastMetaJson.optCleanString("wardrobe_3"))
            if (lastMetaJson.has("cast2_active")) put("cast2_active", lastMetaJson.optBoolean("cast2_active", false))
        }
    }

    private fun saveActiveSessionMirror() {
        if (store.getBoolean("paranoid_mode", false)) return
        val turnsArr = extractTranscriptTurns()
        if (turnsArr.length() > 0) {
            PrivateCryptoVault.saveMirrorSession(
                store,
                (currentPersona() ?: JSONObject()).toString(),
                turnsArr.toString(),
                currentSceneState,
                currentMood
            )
        }
    }

    private fun showOocDialog() {
        val et = EditText(this).apply { hint = "Ask out of character (won't enter story transcript)…" }
        AlertDialog.Builder(this).setTitle("OOC Brainstorm Side-Chat").setView(et)
            .setPositiveButton("Ask") { _, _ ->
                val q = et.text.toString().trim(); if (q.isEmpty()) return@setPositiveButton
                status.text = "Brainstorming OOC\u2026"
                Thread {
                    val req = JSONObject().put("question", q).put("persona", currentPersona()?.let { buildPersona(it) })
                    val r = api.call("/private/ooc", "POST", req, readTimeoutMs = 90_000)
                    runOnUiThread {
                        val ans = r?.optString("answer").orEmpty().trim()
                        AlertDialog.Builder(this@PrivateChatActivity)
                            .setTitle("OOC Note")
                            .setMessage(ans.ifEmpty { "Couldn't get an OOC reply." })
                            .setPositiveButton("Close", null).show()
                        status.text = "Ready."
                    }
                }.start()
            }.setNegativeButton("Cancel", null).show()
    }

    private fun showWardrobeDialog() {
        val p = currentPersona() ?: return
        val n1 = p.optString("name", "1st")
        val n2 = p.optJSONObject("second")?.optString("name", "").orEmpty()
        val n3 = p.optJSONObject("third")?.optString("name", "").orEmpty()
        val slots = ArrayList<Pair<Int, String>>().apply {
            add(1 to n1)
            if (n2.isNotEmpty()) add(2 to n2)
            if (n3.isNotEmpty()) add(3 to n3)
        }
        val box = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(40, 12, 40, 0) }
        val inputs = slots.map { (slot, nm) ->
            EditText(this).apply { hint = "$nm's live outfit right now" }.also { box.addView(it) }
        }
        AlertDialog.Builder(this).setTitle("Live Wardrobe Changer").setView(box)
            .setPositiveButton("Update") { _, _ ->
                Thread {
                    val body = JSONObject()
                    slots.forEachIndexed { idx, (slot, _) ->
                        val v = inputs[idx].text.toString().trim()
                        if (v.isNotEmpty()) body.put("wardrobe_$slot", v)
                    }
                    val r = api.call("/private/wardrobe", "POST", body)
                    runOnUiThread { if (r?.optBoolean("ok") == true) { applySessionMeta(r); status.text = "Live wardrobe updated." } }
                }.start()
            }.setNegativeButton("Cancel", null).show()
    }

    private fun showTimerDialog() {
        val evEt = EditText(this).apply { hint = "Event arriving soon (e.g. Knock at the door)" }
        val turnsEt = EditText(this).apply { hint = "Turns until event (e.g. 3)"; inputType = InputType.TYPE_CLASS_NUMBER }
        val box = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(40, 12, 40, 0); addView(evEt); addView(turnsEt) }
        AlertDialog.Builder(this).setTitle("Countdown Scene Timer").setView(box)
            .setPositiveButton("Start") { _, _ ->
                val ev = evEt.text.toString().trim()
                val n = turnsEt.text.toString().trim().toIntOrNull() ?: 3
                Thread {
                    val r = api.call("/private/timer", "POST", JSONObject().put("event", ev).put("turns", n))
                    runOnUiThread { if (r?.optBoolean("ok") == true) { applySessionMeta(r); refreshHudTextOnly() } }
                }.start()
            }
            .setNeutralButton("Clear Timer") { _, _ ->
                Thread {
                    val r = api.call("/private/timer", "POST", JSONObject().put("event", "").put("turns", 0))
                    runOnUiThread { currentTimerLabel = ""; if (r != null) applySessionMeta(r); refreshHudTextOnly() }
                }.start()
            }
            .setNegativeButton("Cancel", null).show()
    }

    private fun showPeekThoughtDialog() {
        val p = currentPersona() ?: return
        status.text = "Reading silent thought\u2026"
        Thread {
            val req = JSONObject().put("persona", buildPersona(p)).put("unfiltered", p.optBoolean("unfiltered"))
            val r = api.call("/private/peek_thought", "POST", req, readTimeoutMs = 90_000)
            runOnUiThread {
                val th = r?.optString("thought").orEmpty().trim()
                val who = r?.optString("who").orEmpty().ifEmpty { p.optString("name", "Her") }
                AlertDialog.Builder(this@PrivateChatActivity)
                    .setTitle("$who's Inner Thought")
                    .setMessage(th.ifEmpty { "Quiet for now." })
                    .setPositiveButton("Close", null).show()
                refreshHudTextOnly()
            }
        }.start()
    }

    private fun triggerInterject() {
        if (isStreaming) return
        val p = currentPersona() ?: return
        val b = addBubbleView("\u2026", false, turnIndex = currentTurnCount)
        val body = JSONObject().put("persona", buildPersona(p)).put("unfiltered", p.optBoolean("unfiltered"))
        status.text = "Cast reacting\u2026"
        streamReply("/private/interject", body, b, "") {
            transcript.removeView(b)
            status.text = "Couldn't run banter."
        }
    }

    private fun openGestureWheelDialog() {
        val acts = PrivateImmersion.gestureWheelActions()
        val labels = acts.map { it.first }.toTypedArray()
        AlertDialog.Builder(this).setTitle("Physical Gesture / Beat")
            .setItems(labels) { _, w ->
                if (!isStreaming) sendMessageText(acts[w].second)
            }.setNegativeButton("Cancel", null).show()
    }

    private fun startTwistOrPingStream(path: String, extraBody: JSONObject) {
        if (isStreaming) return
        val p = currentPersona() ?: return
        val b = addBubbleView("\u2026", false, turnIndex = currentTurnCount)
        val body = JSONObject(extraBody.toString())
            .put("persona", buildPersona(p))
            .put("unfiltered", p.optBoolean("unfiltered"))
        status.text = "Scene shifting\u2026"
        streamReply(path, body, b, "") {
            transcript.removeView(b)
            status.text = "Couldn't trigger scene shift."
        }
    }

    private fun replayPovForTurn(turnIndex: Int) {
        val p = currentPersona() ?: return
        status.text = "Replaying from her eyes\u2026"
        Thread {
            val req = JSONObject()
                .put("idx", turnIndex)
                .put("persona", buildPersona(p))
                .put("unfiltered", p.optBoolean("unfiltered"))
            val r = api.call("/private/pov_replay", "POST", req, readTimeoutMs = 90_000)
            runOnUiThread {
                val rep = r?.optString("replay").orEmpty().trim()
                val viewer = r?.optString("viewer").orEmpty().ifEmpty { "Her" }
                AlertDialog.Builder(this@PrivateChatActivity)
                    .setTitle("Through $viewer's Eyes (Turn ${turnIndex + 1})")
                    .setMessage(rep.ifEmpty { "Couldn't generate alternate POV." })
                    .setPositiveButton("Close", null).show()
                refreshHudTextOnly()
            }
        }.start()
    }

    private fun openWorldHub() {
        val p = currentPersona()
        val hasMulti = p?.optJSONObject("second")?.optString("name")?.trim()?.isNotEmpty() == true
        PrivateWorldEngine.openWorldHub(
            activity = this,
            api = api,
            meta = lastMetaJson,
            persona = p?.let { buildPersona(it) },
            hasMultipleGirls = hasMulti,
            onMetaApplied = { m -> applySessionMeta(m); refreshHudTextOnly() },
            onStatus = { status.text = it }
        )
    }

    private fun openStoryStudio() {
        val list = personas()
        val p = currentPersona()?.let { buildPersona(it) }
        PrivateStoryStudio.openStudioDialog(
            activity = this,
            api = api,
            personas = list,
            activePersona = p,
            onLaunchUploadFile = { cb ->
                onStoryFilePicked = cb
                storyFileImporter.launch(arrayOf("*/*"))
            },
            onExportBlankTemplate = {
                pendingDocxLines = PrivateStoryStudio.buildBlankStoryTemplateLines()
                docxExporter.launch("Homemade_Story_Template.docx")
            },
            onActSessionStarted = { r ->
                val castName = r.optString("cast_name", "").trim()
                if (castName.isNotEmpty()) {
                    val allP = personas()
                    for (i in 0 until allP.length()) {
                        if (allP.getJSONObject(i).optString("name", "").trim().equals(castName, ignoreCase = true)) {
                            if (i != selected()) {
                                refreshPersonas(i)
                            }
                            break
                        }
                    }
                }
                transcript.removeAllViews()
                lastBotBubble = null
                lastUserBubble = null
                currentTurnCount = 0
                sessionActive = false
                openerAttemptedForSession = false
                applySessionMeta(r)
                updateStartModeUi()
                refreshHudTextOnly()
                status.text = "Cast \"${r.optString("title", "Story")}\" \u00b7 ${r.optString("act_title", "Act 1")}"
                openScene(force = true)
            },
            onStatus = { status.text = it }
        )
    }
}
