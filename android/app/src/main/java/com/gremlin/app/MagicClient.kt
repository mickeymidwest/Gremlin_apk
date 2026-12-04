package com.gremlin.app

import android.content.Context
import android.content.SharedPreferences
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.Uri
import android.provider.OpenableColumns
import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedOutputStream
import java.io.File
import java.io.OutputStream
import java.io.OutputStreamWriter
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.util.UUID
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong

/**
 * Full-app behavior: at home, the desktop's whole orchestrator (all
 * local models, consult, everything) is one fast LAN hop away, so use
 * it. Away from home, that's not reachable at all -- fall back to
 * calling Gemini directly with the phone's own stored API
 * keys, in the same persona voice cached from the last time the
 * desktop was reachable. This deliberately does NOT reimplement the
 * router/persona/consult machinery in Kotlin -- that logic stays in
 * one place (magic_core), and the phone either borrows it over the
 * network or falls back to a much simpler direct call.
 */
/** Running token total for the WHOLE conversation (not just this
 * turn) -- the desktop computes this from the full on-disk transcript,
 * see magic_core/history.py ConversationHistory.usage_totals. Null
 * when the desktop didn't send one (away-mode, an old server, or a
 * backend that doesn't report usage). */
data class TokenUsage(val promptTokens: Int, val completionTokens: Int, val totalTokens: Int)

data class ChatResult(
    val answer: String,
    val source: String,
    val tokenUsage: TokenUsage? = null,
    val head: String = "",
    val activities: List<ChatTranscript.ActivityEvent> = emptyList(),
    val interrupted: Boolean = false,
    val jobId: String = "",
    val lastEventId: Int = 0,
)

data class ThreadSummary(
    val threadId: String,
    val title: String,
    val pinned: Boolean,
    val messageCount: Int,
    val preview: String,
    val updatedAt: Double,
)

data class ThreadMessage(
    val id: Long,
    val role: String,
    val content: String,
    val createdAt: Double,
)

data class BattleStatusSnapshot(
    val paused: Boolean,
    val mode: String,
    val pausedUntil: String?,
    val reason: String,
    val lastDigest: String,
    val boutsAttempted: Int,
    val boutsPassed: Int,
    val passRate: Double?,
    val firstTryPasses: Int,
    val repairedPasses: Int,
    val verifiedExemplars: Int,
)

data class SkillsCounts(
    val all: Int,
    val passed: Int,
    val failed: Int,
    val draft: Int,
    val trashed: Int = 0,
)

data class SkillCardItem(
    val id: String,
    val filename: String,
    val title: String,
    val status: String,
    val rawStatus: String,
    val category: String,
    val passCount: Int,
    val failCount: Int,
    val score: Double?,
    val chars: Int,
    val updatedAt: Double,
    val preview: String,
    val content: String,
)

data class SkillsListResult(
    val counts: SkillsCounts,
    val items: List<SkillCardItem>,
)

data class UploadedAttachment(
    val attachmentId: String,
    val filename: String,
    val mimeType: String,
    val sizeBytes: Long,
    val kind: String,
    val suggestedAction: String,
)

data class NetsecBriefSummary(
    val unackedAlerts: Int,
    val lastHostScore: Int?,
    val knownDevices: Int,
)

data class DatasetSaveResult(
    val ok: Boolean,
    val duplicate: Boolean = false,
    val totalExemplars: Int = 0,
    val target: Int = 200,
    val error: String? = null,
)

/** One project Magic has built on the desktop (build_project ->
 * ~/Downloads/<name>/), as listed by GET /builds. */
data class BuildInfo(
    val name: String,
    val goal: String,
    val sizeBytes: Long,
    val fileCount: Int,
    val tooBig: Boolean,
    /** if the build is exactly one file, its name (e.g. "magic.apk") --
     *  the app pulls it raw so an .apk installs with no unzip. "" otherwise. */
    val singleFile: String = "",
    val id: String = name,
    val version: String = "",
) {
    val isApk: Boolean get() = singleFile.endsWith(".apk", ignoreCase = true)
}

data class BuildsClearResult(
    val ok: Boolean,
    val deleted: List<String> = emptyList(),
    val deletedCount: Int = 0,
    val freedBytes: Long = 0L,
    val remaining: Int = 0,
    val builds: List<BuildInfo> = emptyList(),
    val error: String? = null,
)

/** Result of an admin-token-gated call (slash commands in
 * MainActivity) -- deliberately the same (ok, message) shape for
 * /root, /snapshots, and /rollback so sendMessage() can render all
 * three through one appendSystemTurn call. */
data class AdminResult(val ok: Boolean, val message: String)

data class PendingApproval(
    val approvalId: String,
    val threadId: String,
    val hookName: String,
    val toolName: String,
    val commandPreview: String,
    val reason: String,
    val riskLevel: String,
    val promptTitle: String,
    val createdAt: Double,
    val expiresAt: Double,
    val status: String,
)

data class ThreadSearchHit(
    val id: Long,
    val threadId: String,
    val role: String,
    val snippet: String,
    val createdAt: Double,
    val rank: Double,
)

data class OverrideEndResult(
    val ok: Boolean,
    val killedProcesses: List<String> = emptyList(),
    val cancelledTasks: Int = 0,
    val clearedApprovals: Int = 0,
    val answer: String = "",
    val error: String? = null,
)

class MagicClient(private val prefs: SharedPreferences, private val appContext: Context) {

    // Short connect timeout for the desktop attempt -- on the home LAN
    // this connects almost instantly, so it costs nothing there. Away
    // from home it means falling back quickly instead of hanging.
    private val desktopConnectTimeoutMs = 4_000
    // Once CONNECTED, give the desktop real time to answer before giving
    // up and falling back to away-mode. A desktop turn can legitimately
    // run minutes: intent classification, a model swap on an 8GB card, a
    // consult across several models, or a natural-language self-edit.
    // Timing out at 2 minutes was the main reason a paired phone kept
    // falling back to away-mode mid-conversation and answering with a
    // different voice. This only extends the wait when the desktop is
    // actually working -- an unreachable desktop still fails fast at
    // connect (desktopConnectTimeoutMs above).
    private val desktopReadTimeoutMs = 300_000
    // Streaming SSE endpoints emit `: keepalive\n\n` every 10s while long
    // builds/generation/gates are running, so use readTimeout = 0 (infinite)
    // and rely on the keepalive watchdog to detect truly silent dead sockets.
    private val desktopSseReadTimeoutMs = 0
    private val sseKeepaliveTimeoutMs = 35_000L

    // Away-mode exchanges the desktop doesn't know about yet -- queued
    // here, sent along with the next message that actually reaches the
    // desktop, then cleared only once the desktop confirms it got them.
    // Never cleared on a failed send, so a dropped connection mid-sync
    // just means it tries again next time rather than losing anything.
    private val pendingSyncFile: File by lazy { File(appContext.filesDir, "pending_sync.jsonl") }

    private fun appendPendingSync(prompt: String, answer: String, source: String) {
        try {
            val entry = JSONObject().apply {
                put("prompt", prompt)
                put("answer", answer)
                put("source", source)
                put("timestamp", System.currentTimeMillis() / 1000.0)
            }
            pendingSyncFile.appendText(entry.toString() + "\n")
        } catch (e: Exception) {
            // Best-effort -- losing a queued sync entry isn't fatal, the
            // away-mode answer itself already succeeded and was shown.
        }
    }

    private fun readPendingSync(): JSONArray {
        val arr = JSONArray()
        if (!pendingSyncFile.exists()) return arr
        try {
            pendingSyncFile.readLines().forEach { line ->
                if (line.isNotBlank()) arr.put(JSONObject(line))
            }
        } catch (e: Exception) {
            // Malformed queue file -- better to skip syncing this round
            // than crash the whole chat call over stale local data.
        }
        return arr
    }

    private fun clearPendingSync() {
        try {
            pendingSyncFile.delete()
        } catch (e: Exception) {
        }
    }

    private fun hasAnyNetwork(): Boolean {
        val cm = appContext.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return true
        val network = cm.activeNetwork ?: return false
        val capabilities = cm.getNetworkCapabilities(network) ?: return false
        return capabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
    }

    fun chat(
        message: String,
        threadId: String? = null,
        attachmentIds: List<String> = emptyList(),
    ): ChatResult {
        val host = prefs.getString("host", null)
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null)

        // Skip straight to away-mode when there's clearly no network at
        // all, rather than waiting out a connect timeout for nothing.
        if (hasAnyNetwork() && host != null && port != 0 && token != null) {
            try {
                val pending = readPendingSync()
                val reply = postToDesktop(host, port, token, message, pending, threadId, attachmentIds)
                if (pending.length() > 0) clearPendingSync() // only after the server actually got them
                refreshCachedPersonaVoice(host, port, token) // best-effort, keeps away-mode voice current
                return ChatResult(reply.answer, "desktop", reply.usage, reply.head, reply.activities)
            } catch (e: Exception) {
                // Desktop configured but unreachable -- fall through to away-mode.
            }
        }

        val result = chatAway(message)
        if (result.source == "gemini") {
            appendPendingSync(message, result.answer, result.source)
        }
        return result
    }

    /**
     * Streams the desktop's POST /chat/stream (Server-Sent Events).
     * Emits `onActivity` for live tool/search/thinking steps, `onDelta` per token
     * chunk, and `onDone` once at settlement. If an active SSE stream drops mid-flight
     * before receiving `done`, emits an `interrupted` ChatResult preserving any
     * streamed partial text so the UI can show tap-to-retry cleanly.
     */
    @Volatile private var activeStream: HttpURLConnection? = null
    @Volatile private var streamCancelled = false

    /** Call on the UI thread before starting a chat, so a Stop tapped
     *  right after Send can't be wiped out by the worker starting late. */
    fun prepareStream() {
        streamCancelled = false
    }

    /** Falls back to the blocking path, unless the user already stopped. */
    private fun chatUnlessStopped(
        message: String,
        threadId: String? = null,
        attachmentIds: List<String> = emptyList(),
        onDone: (ChatResult) -> Unit,
    ) {
        if (streamCancelled) onDone(ChatResult("", "stopped"))
        else onDone(chat(message, threadId = threadId, attachmentIds = attachmentIds))
    }

    /** Out-of-band emergency kill switch (`POST /override/end`) with short 5s timeout so
     *  it never blocks behind an active SSE stream. */
    fun postOverrideEnd(reason: String = "android stop"): OverrideEndResult {
        val host = prefs.getString("host", null) ?: return OverrideEndResult(false, error = "Not paired with a desktop")
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return OverrideEndResult(false, error = "Missing pairing token")
        if (port == 0) return OverrideEndResult(false, error = "Invalid desktop port")
        return try {
            val c = (URL("http://$host:$port/override/end").openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                doOutput = true
                setRequestProperty("Authorization", "Bearer $token")
                setRequestProperty("Content-Type", "application/json")
                connectTimeout = 4_000
                readTimeout = 5_000
            }
            OutputStreamWriter(c.outputStream).use {
                it.write(JSONObject().put("reason", reason).toString())
            }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val text = stream?.bufferedReader()?.use { it.readText() } ?: "{}"
            val parsed = SseParser.parseOverrideEndSummary(text)
            if (code in 200..299 && parsed.ok) {
                OverrideEndResult(
                    ok = true,
                    killedProcesses = parsed.killedProcesses,
                    cancelledTasks = parsed.cancelledTasks,
                    clearedApprovals = parsed.clearedApprovals,
                    answer = parsed.answer,
                )
            } else {
                val json = try { JSONObject(text) } catch (_: Exception) { JSONObject() }
                OverrideEndResult(false, error = json.optString("error", "HTTP $code"))
            }
        } catch (e: Exception) {
            OverrideEndResult(false, error = e.message ?: e.javaClass.simpleName)
        }
    }

    /** Ends the reply in progress. Closing the connection stops the
     *  generation on the desktop; the partial answer comes back through
     *  chatStream's onDone with source "stopped". */
    fun cancelStream() {
        streamCancelled = true
        try { activeStream?.disconnect() } catch (_: Exception) {}
    }

    /** Stops running desktop jobs through /admin/abort. */
    fun abortJobs(): AdminResult {
        val (host, port, adminToken) = adminCreds() ?: return AdminResult(false, adminCredsError())
        return try {
            val c = URL("http://$host:$port/admin/abort").openConnection() as HttpURLConnection
            c.requestMethod = "POST"
            c.setRequestProperty("X-Admin-Token", adminToken)
            c.connectTimeout = 5_000
            c.readTimeout = 15_000
            val code = c.responseCode
            AdminResult(code in 200..299, if (code in 200..299) "Stopped running jobs." else "Abort failed: HTTP $code")
        } catch (e: Exception) {
            AdminResult(false, "Couldn't reach desktop: ${e.message}")
        }
    }

    /** Summon the Hydra's deep head (the big MoE). Slow -- minutes. */
    fun deep(message: String): JSONObject? {
        val host = prefs.getString("host", null) ?: return null
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return null
        return try {
            val c = (URL("http://$host:$port/deep").openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                setRequestProperty("Content-Type", "application/json")
                setRequestProperty("Authorization", "Bearer $token")
                connectTimeout = 10_000
                readTimeout = 900_000
                doOutput = true
            }
            OutputStreamWriter(c.outputStream).use {
                it.write(JSONObject().put("message", message).put("token", token).toString())
            }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            JSONObject(stream?.bufferedReader()?.use { r -> r.readText() } ?: "{}")
        } catch (e: Exception) { null }
    }

    private fun parsePendingApproval(obj: JSONObject): PendingApproval = PendingApproval(
        approvalId = obj.optString("approval_id", ""),
        threadId = obj.optString("thread_id", ""),
        hookName = obj.optString("hook_name", ""),
        toolName = obj.optString("tool_name", ""),
        commandPreview = obj.optString("command_preview", ""),
        reason = obj.optString("reason", ""),
        riskLevel = obj.optString("risk_level", "medium"),
        promptTitle = obj.optString("prompt_title", "Approval required"),
        createdAt = obj.optDouble("created_at", 0.0),
        expiresAt = obj.optDouble("expires_at", 0.0),
        status = obj.optString("status", "pending"),
    )

    fun getPendingApprovals(): Pair<List<PendingApproval>, String?> {
        val host = prefs.getString("host", null) ?: return emptyList<PendingApproval>() to "Not paired"
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return emptyList<PendingApproval>() to "Missing token"
        if (port == 0) return emptyList<PendingApproval>() to "Invalid port"
        return try {
            val c = (URL("http://$host:$port/approvals/pending").openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                setRequestProperty("Authorization", "Bearer $token")
                connectTimeout = desktopConnectTimeoutMs
                readTimeout = 8_000
            }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val text = stream?.bufferedReader()?.use { it.readText() } ?: "{}"
            val json = JSONObject(text)
            if (code !in 200..299) return emptyList<PendingApproval>() to json.optString("error", "HTTP $code")
            val arr = json.optJSONArray("pending") ?: JSONArray()
            val out = mutableListOf<PendingApproval>()
            for (i in 0 until arr.length()) {
                val item = arr.optJSONObject(i) ?: continue
                val parsed = parsePendingApproval(item)
                if (parsed.approvalId.isNotEmpty()) out.add(parsed)
            }
            out to null
        } catch (e: Exception) {
            emptyList<PendingApproval>() to (e.message ?: e.javaClass.simpleName)
        }
    }

    fun resolveApproval(approvalId: String, decision: String, note: String = ""): Pair<JSONObject?, String?> {
        val host = prefs.getString("host", null) ?: return null to "Not paired"
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return null to "Missing token"
        if (port == 0) return null to "Invalid port"
        return try {
            val encodedId = URLEncoder.encode(approvalId, "UTF-8")
            val c = (URL("http://$host:$port/approvals/$encodedId").openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                doOutput = true
                setRequestProperty("Authorization", "Bearer $token")
                setRequestProperty("Content-Type", "application/json")
                connectTimeout = desktopConnectTimeoutMs
                readTimeout = 10_000
            }
            OutputStreamWriter(c.outputStream).use {
                it.write(JSONObject().put("decision", decision).put("note", note).toString())
            }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val text = stream?.bufferedReader()?.use { it.readText() } ?: "{}"
            val json = JSONObject(text)
            if (code in 200..299 && json.optBoolean("ok", true)) json to null
            else null to json.optString("error", "HTTP $code")
        } catch (e: Exception) {
            null to (e.message ?: e.javaClass.simpleName)
        }
    }

    fun searchThreads(query: String, limit: Int = 20): Pair<List<ThreadSearchHit>, String?> {
        val host = prefs.getString("host", null) ?: return emptyList<ThreadSearchHit>() to "Not paired"
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return emptyList<ThreadSearchHit>() to "Missing token"
        if (port == 0) return emptyList<ThreadSearchHit>() to "Invalid port"
        return try {
            val encodedQ = URLEncoder.encode(query.trim(), "UTF-8")
            val url = URL("http://$host:$port/threads/search?q=$encodedQ&limit=$limit")
            val c = (url.openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                setRequestProperty("Authorization", "Bearer $token")
                connectTimeout = desktopConnectTimeoutMs
                readTimeout = 10_000
            }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val text = stream?.bufferedReader()?.use { it.readText() } ?: "{}"
            val json = JSONObject(text)
            if (code !in 200..299) return emptyList<ThreadSearchHit>() to json.optString("error", "HTTP $code")
            val arr = json.optJSONArray("results") ?: JSONArray()
            val out = mutableListOf<ThreadSearchHit>()
            for (i in 0 until arr.length()) {
                val r = arr.optJSONObject(i) ?: continue
                out.add(
                    ThreadSearchHit(
                        id = r.optLong("id", 0L),
                        threadId = r.optString("thread_id", ""),
                        role = r.optString("role", ""),
                        snippet = r.optString("snippet", ""),
                        createdAt = r.optDouble("created_at", 0.0),
                        rank = r.optDouble("rank", 0.0),
                    )
                )
            }
            out to null
        } catch (e: Exception) {
            emptyList<ThreadSearchHit>() to (e.message ?: e.javaClass.simpleName)
        }
    }

    fun listThreads(limit: Int = 100): Pair<List<ThreadSummary>, String?> {
        val host = prefs.getString("host", null) ?: return emptyList<ThreadSummary>() to "Not paired"
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return emptyList<ThreadSummary>() to "Missing token"
        if (port == 0) return emptyList<ThreadSummary>() to "Invalid port"
        return try {
            val c = (URL("http://$host:$port/threads?limit=$limit").openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                setRequestProperty("Authorization", "Bearer $token")
                connectTimeout = desktopConnectTimeoutMs
                readTimeout = 10_000
            }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val text = stream?.bufferedReader()?.use { it.readText() } ?: "{}"
            val json = JSONObject(text)
            if (code !in 200..299) return emptyList<ThreadSummary>() to json.optString("error", "HTTP $code")
            val arr = json.optJSONArray("threads") ?: JSONArray()
            val out = mutableListOf<ThreadSummary>()
            for (i in 0 until arr.length()) {
                val o = arr.optJSONObject(i) ?: continue
                val tid = o.optString("thread_id", "")
                if (tid.isEmpty()) continue
                out.add(
                    ThreadSummary(
                        threadId = tid,
                        title = o.optString("title", tid),
                        pinned = o.optBoolean("pinned", false),
                        messageCount = o.optInt("message_count", 0),
                        preview = o.optString("preview", ""),
                        updatedAt = o.optDouble("updated_at", 0.0),
                    )
                )
            }
            out to null
        } catch (e: Exception) {
            emptyList<ThreadSummary>() to (e.message ?: e.javaClass.simpleName)
        }
    }

    fun getThreadMessages(threadId: String, limit: Int = 100): Pair<List<ThreadMessage>, String?> {
        val host = prefs.getString("host", null) ?: return emptyList<ThreadMessage>() to "Not paired"
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return emptyList<ThreadMessage>() to "Missing token"
        if (port == 0) return emptyList<ThreadMessage>() to "Invalid port"
        return try {
            val enc = URLEncoder.encode(threadId, "UTF-8")
            val c = (URL("http://$host:$port/threads/$enc?limit=$limit").openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                setRequestProperty("Authorization", "Bearer $token")
                connectTimeout = desktopConnectTimeoutMs
                readTimeout = 10_000
            }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val json = JSONObject(stream?.bufferedReader()?.use { it.readText() } ?: "{}")
            if (code !in 200..299) return emptyList<ThreadMessage>() to json.optString("error", "HTTP $code")
            val arr = json.optJSONArray("messages") ?: JSONArray()
            val out = mutableListOf<ThreadMessage>()
            for (i in 0 until arr.length()) {
                val m = arr.optJSONObject(i) ?: continue
                out.add(
                    ThreadMessage(
                        id = m.optLong("id", 0L),
                        role = m.optString("role", "user"),
                        content = m.optString("content", ""),
                        createdAt = m.optDouble("created_at", 0.0),
                    )
                )
            }
            out to null
        } catch (e: Exception) {
            emptyList<ThreadMessage>() to (e.message ?: e.javaClass.simpleName)
        }
    }

    fun updateThreadMeta(threadId: String, title: String? = null, pinned: Boolean? = null): Pair<ThreadSummary?, String?> {
        val host = prefs.getString("host", null) ?: return null to "Not paired"
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return null to "Missing token"
        if (port == 0) return null to "Invalid port"
        return try {
            val enc = URLEncoder.encode(threadId, "UTF-8")
            val c = (URL("http://$host:$port/threads/$enc").openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                doOutput = true
                setRequestProperty("Authorization", "Bearer $token")
                setRequestProperty("Content-Type", "application/json")
                connectTimeout = desktopConnectTimeoutMs
                readTimeout = 10_000
            }
            val body = JSONObject()
            if (title != null) body.put("title", title)
            if (pinned != null) body.put("pinned", pinned)
            OutputStreamWriter(c.outputStream).use { it.write(body.toString()) }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val json = JSONObject(stream?.bufferedReader()?.use { it.readText() } ?: "{}")
            if (code !in 200..299 || !json.optBoolean("ok", true)) {
                return null to json.optString("error", "HTTP $code")
            }
            val t = json.optJSONObject("thread") ?: return null to null
            ThreadSummary(
                threadId = t.optString("thread_id", threadId),
                title = t.optString("title", threadId),
                pinned = t.optBoolean("pinned", false),
                messageCount = t.optInt("message_count", 0),
                preview = t.optString("preview", ""),
                updatedAt = t.optDouble("updated_at", 0.0),
            ) to null
        } catch (e: Exception) {
            null to (e.message ?: e.javaClass.simpleName)
        }
    }

    fun deleteThread(threadId: String): Pair<Boolean, String?> {
        val host = prefs.getString("host", null) ?: return false to "Not paired"
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return false to "Missing token"
        if (port == 0) return false to "Invalid port"
        return try {
            val enc = URLEncoder.encode(threadId, "UTF-8")
            val c = (URL("http://$host:$port/threads/$enc").openConnection() as HttpURLConnection).apply {
                requestMethod = "DELETE"
                setRequestProperty("Authorization", "Bearer $token")
                connectTimeout = desktopConnectTimeoutMs
                readTimeout = 10_000
            }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val json = JSONObject(stream?.bufferedReader()?.use { it.readText() } ?: "{}")
            if (code in 200..299 && json.optBoolean("ok", true)) true to null
            else false to json.optString("error", "HTTP $code")
        } catch (e: Exception) {
            false to (e.message ?: e.javaClass.simpleName)
        }
    }

    fun fetchNetsecSummary(): NetsecBriefSummary? {
        val host = prefs.getString("host", null) ?: return null
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return null
        if (port == 0) return null
        return try {
            val c = (URL("http://$host:$port/netsec/summary").openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                setRequestProperty("Authorization", "Bearer $token")
                connectTimeout = 3_000
                readTimeout = 5_000
            }
            if (c.responseCode !in 200..299) return null
            val json = JSONObject(c.inputStream.bufferedReader().use { it.readText() })
            if (!json.optBoolean("ok", true)) return null
            val scoreVal = if (json.isNull("last_host_score")) null else json.optInt("last_host_score")
            NetsecBriefSummary(
                unackedAlerts = json.optInt("unacked_alerts", 0),
                lastHostScore = scoreVal,
                knownDevices = json.optInt("known_devices", 0),
            )
        } catch (_: Exception) {
            null
        }
    }

    fun uploadAttachment(uri: Uri, filenameHint: String? = null): Pair<UploadedAttachment?, String?> {
        val host = prefs.getString("host", null) ?: return null to "Not paired with a desktop"
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return null to "Missing pairing token"
        if (port == 0) return null to "Invalid desktop port"
        var filename = filenameHint?.trim().orEmpty()
        if (filename.isEmpty()) {
            try {
                appContext.contentResolver.query(uri, null, null, null, null)?.use { cursor ->
                    val idx = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                    if (idx >= 0 && cursor.moveToFirst()) {
                        filename = cursor.getString(idx)?.trim().orEmpty()
                    }
                }
            } catch (_: Exception) {}
        }
        if (filename.isEmpty()) {
            filename = uri.lastPathSegment?.substringAfterLast('/') ?: "upload.bin"
        }
        val safeName = filename.replace("\"", "").replace("\r", "").replace("\n", "")
        val mime = try { appContext.contentResolver.getType(uri) ?: "application/octet-stream" } catch (_: Exception) { "application/octet-stream" }
        val boundary = "----MagicBoundary${UUID.randomUUID().toString().replace("-", "")}"

        return try {
            val c = (URL("http://$host:$port/attachments/upload").openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                doOutput = true
                setChunkedStreamingMode(65536)
                setRequestProperty("Authorization", "Bearer $token")
                setRequestProperty("Content-Type", "multipart/form-data; boundary=$boundary")
                connectTimeout = desktopConnectTimeoutMs
                readTimeout = 180_000
            }
            val headerBytes = (
                "--$boundary\r\n" +
                    "Content-Disposition: form-data; name=\"file\"; filename=\"$safeName\"\r\n" +
                    "Content-Type: $mime\r\n\r\n"
                ).toByteArray(Charsets.UTF_8)
            val tailBytes = "\r\n--$boundary--\r\n".toByteArray(Charsets.UTF_8)

            BufferedOutputStream(c.outputStream, 65536).use { out ->
                out.write(headerBytes)
                appContext.contentResolver.openInputStream(uri)?.use { input ->
                    val buf = ByteArray(65536)
                    while (true) {
                        val n = input.read(buf)
                        if (n <= 0) break
                        out.write(buf, 0, n)
                    }
                } ?: return null to "Couldn't open selected file"
                out.write(tailBytes)
                out.flush()
            }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val text = stream?.bufferedReader()?.use { it.readText() } ?: "{}"
            val json = JSONObject(text)
            if (code !in 200..299 || !json.optBoolean("ok", true)) {
                return null to json.optString("error", if (code == 413) "File exceeds size limit" else "HTTP $code")
            }
            UploadedAttachment(
                attachmentId = json.optString("attachment_id", ""),
                filename = json.optString("filename", safeName),
                mimeType = json.optString("mime_type", mime),
                sizeBytes = json.optLong("size_bytes", 0L),
                kind = json.optString("kind", "binary"),
                suggestedAction = json.optString("suggested_action", "chat"),
            ) to null
        } catch (e: Exception) {
            null to (e.message ?: e.javaClass.simpleName)
        }
    }

    fun chatStream(
        message: String,
        reroll: Boolean = false,
        cont: Boolean = false,
        threadId: String? = null,
        attachmentIds: List<String> = emptyList(),
        onDelta: (String) -> Unit,
        onDone: (ChatResult) -> Unit,
        onApprovalRequired: (PendingApproval) -> Unit = {},
        onApprovalResolved: (JSONObject) -> Unit = {},
        onActivity: (ChatTranscript.ActivityEvent) -> Unit = {},
        onJobStarted: (String) -> Unit = {},
    ) {
        val host = prefs.getString("host", null)
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null)

        if (!hasAnyNetwork() || host == null || port == 0 || token == null) {
            chatUnlessStopped(message, threadId, attachmentIds, onDone); return
        }
        // A queued away-mode exchange needs the pending_sync ride-along
        // that only the plain /chat path does -- take it this turn.
        if (readPendingSync().length() > 0) {
            chatUnlessStopped(message, threadId, attachmentIds, onDone); return
        }
        if (message.trimStart().startsWith("/build", ignoreCase = true)) {
            buildStream(
                message = message,
                threadId = threadId,
                source = "chat",
                onDelta = onDelta,
                onDone = onDone,
                onApprovalRequired = onApprovalRequired,
                onApprovalResolved = onApprovalResolved,
                onActivity = onActivity,
                onJobStarted = onJobStarted,
            )
            return
        }

        val body = JSONObject().put("message", message).put("token", token).put("reroll", reroll)
        if (cont) body.put("continue", true)
        if (!threadId.isNullOrBlank()) body.put("thread", threadId)
        if (attachmentIds.isNotEmpty()) body.put("attachment_ids", JSONArray(attachmentIds))

        streamSseEndpoint(
            host = host,
            port = port,
            token = token,
            urlString = "http://$host:$port/chat/stream",
            method = "POST",
            body = body,
            lastEventIdHint = 0,
            priorAnswer = "",
            fallbackOnConnectFail = { chat(message, threadId = threadId, attachmentIds = attachmentIds) },
            onDelta = onDelta,
            onDone = onDone,
            onApprovalRequired = onApprovalRequired,
            onApprovalResolved = onApprovalResolved,
            onActivity = onActivity,
            onJobStarted = onJobStarted,
        )
    }

    /** Route explicit `/build` requests or Builds-tab launches directly to the
     *  desktop 5-stage adversarial Hive verification gate over SSE. Never falls
     *  back to plain chat/Deep markdown output. */
    fun buildStream(
        message: String,
        name: String = "",
        goal: String = "",
        threadId: String? = null,
        source: String = "chat",
        onDelta: (String) -> Unit,
        onDone: (ChatResult) -> Unit,
        onApprovalRequired: (PendingApproval) -> Unit = {},
        onApprovalResolved: (JSONObject) -> Unit = {},
        onActivity: (ChatTranscript.ActivityEvent) -> Unit = {},
        onJobStarted: (String) -> Unit = {},
    ) {
        val host = prefs.getString("host", null)
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null)
        if (!hasAnyNetwork() || host == null || port == 0 || token == null) {
            onDone(ChatResult("Desktop not paired or unreachable for Hive /build.", "build", interrupted = false))
            return
        }
        val body = JSONObject()
            .put("message", message)
            .put("source", source)
            .put("token", token)
        if (name.isNotBlank()) body.put("name", name)
        if (goal.isNotBlank()) body.put("goal", goal)
        if (!threadId.isNullOrBlank()) body.put("thread", threadId)

        streamSseEndpoint(
            host = host,
            port = port,
            token = token,
            urlString = "http://$host:$port/build/stream",
            method = "POST",
            body = body,
            lastEventIdHint = 0,
            priorAnswer = "",
            fallbackOnConnectFail = null,
            onDelta = onDelta,
            onDone = onDone,
            onApprovalRequired = onApprovalRequired,
            onApprovalResolved = onApprovalResolved,
            onActivity = onActivity,
            onJobStarted = onJobStarted,
        )
    }

    /** Stream `/deep` reasoning over SSE with 10s server keepalives and job_id reconnect support. */
    fun deepStream(
        message: String,
        threadId: String? = null,
        onDelta: (String) -> Unit,
        onDone: (ChatResult) -> Unit,
        onApprovalRequired: (PendingApproval) -> Unit = {},
        onApprovalResolved: (JSONObject) -> Unit = {},
        onActivity: (ChatTranscript.ActivityEvent) -> Unit = {},
        onJobStarted: (String) -> Unit = {},
    ) {
        val host = prefs.getString("host", null)
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null)
        if (!hasAnyNetwork() || host == null || port == 0 || token == null) {
            onDone(ChatResult("Desktop not paired or unreachable for /deep.", "deep brain", interrupted = false))
            return
        }
        val body = JSONObject().put("message", message).put("token", token)
        if (!threadId.isNullOrBlank()) body.put("thread", threadId)

        streamSseEndpoint(
            host = host,
            port = port,
            token = token,
            urlString = "http://$host:$port/deep/stream",
            method = "POST",
            body = body,
            lastEventIdHint = 0,
            priorAnswer = "",
            fallbackOnConnectFail = {
                val r = deep(message)
                val ans = r?.optString("answer").orEmpty()
                if (ans.isNotEmpty()) {
                    ChatResult(ans, r?.optString("source", "deep brain").orEmpty().ifEmpty { "deep brain" })
                } else {
                    ChatResult(r?.optString("error")?.ifEmpty { null } ?: "The deep head couldn’t answer.", "deep brain")
                }
            },
            onDelta = onDelta,
            onDone = onDone,
            onApprovalRequired = onApprovalRequired,
            onApprovalResolved = onApprovalResolved,
            onActivity = onActivity,
            onJobStarted = onJobStarted,
        )
    }

    /** Resume an interrupted persistent SSE job (Hive /build, /deep, or /chat/stream)
     *  starting after `lastEventId`, replaying missed stage events without restarting. */
    fun resumeJobStream(
        jobId: String,
        lastEventId: Int = 0,
        priorAnswer: String = "",
        onDelta: (String) -> Unit,
        onDone: (ChatResult) -> Unit,
        onApprovalRequired: (PendingApproval) -> Unit = {},
        onApprovalResolved: (JSONObject) -> Unit = {},
        onActivity: (ChatTranscript.ActivityEvent) -> Unit = {},
        onJobStarted: (String) -> Unit = {},
    ) {
        val host = prefs.getString("host", null)
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null)
        if (!hasAnyNetwork() || host == null || port == 0 || token == null || jobId.isBlank()) {
            onDone(
                ChatResult(
                    answer = priorAnswer,
                    source = "interrupted",
                    interrupted = true,
                    jobId = jobId,
                    lastEventId = lastEventId,
                )
            )
            return
        }
        val encJob = URLEncoder.encode(jobId, "UTF-8")
        streamSseEndpoint(
            host = host,
            port = port,
            token = token,
            urlString = "http://$host:$port/jobs/$encJob/stream?last_event_id=$lastEventId",
            method = "GET",
            body = null,
            lastEventIdHint = lastEventId,
            priorAnswer = priorAnswer,
            initialJobId = jobId,
            fallbackOnConnectFail = null,
            onDelta = onDelta,
            onDone = onDone,
            onApprovalRequired = onApprovalRequired,
            onApprovalResolved = onApprovalResolved,
            onActivity = onActivity,
            onJobStarted = onJobStarted,
        )
    }

    private fun streamSseEndpoint(
        host: String,
        port: Int,
        token: String,
        urlString: String,
        method: String = "POST",
        body: JSONObject? = null,
        lastEventIdHint: Int = 0,
        priorAnswer: String = "",
        initialJobId: String = "",
        fallbackOnConnectFail: (() -> ChatResult)? = null,
        onDelta: (String) -> Unit,
        onDone: (ChatResult) -> Unit,
        onApprovalRequired: (PendingApproval) -> Unit,
        onApprovalResolved: (JSONObject) -> Unit,
        onActivity: (ChatTranscript.ActivityEvent) -> Unit,
        onJobStarted: (String) -> Unit,
    ) {
        var connection: HttpURLConnection? = null
        var answer = StringBuilder(priorAnswer)
        val seenActivities = mutableListOf<ChatTranscript.ActivityEvent>()
        var streamOpened = false
        var receivedDone = false
        var currentJobId = initialJobId
        var notifiedJobId = false
        var lastSeenEventId = lastEventIdHint.coerceAtLeast(0)
        var pendingEventId = 0
        val completed = AtomicBoolean(false)
        val lastActivityMs = AtomicLong(System.currentTimeMillis())

        fun maybeNotifyJobId(jid: String) {
            if (jid.isNotBlank() && (!notifiedJobId || currentJobId != jid)) {
                currentJobId = jid
                notifiedJobId = true
                onJobStarted(jid)
            }
        }

        try {
            val url = URL(urlString)
            connection = (url.openConnection() as HttpURLConnection).also { activeStream = it }.apply {
                requestMethod = method
                setRequestProperty("Authorization", "Bearer $token")
                setRequestProperty("Accept", "text/event-stream")
                if (lastEventIdHint > 0) {
                    setRequestProperty("Last-Event-ID", lastEventIdHint.toString())
                }
                connectTimeout = desktopConnectTimeoutMs
                readTimeout = desktopSseReadTimeoutMs
                if (method == "POST" && body != null) {
                    setRequestProperty("Content-Type", "application/json")
                    doOutput = true
                }
            }
            if (method == "POST" && body != null) {
                OutputStreamWriter(connection.outputStream).use {
                    it.write(body.toString())
                }
            }
            val code = connection.responseCode
            if (code !in 200..299) {
                activeStream = null
                connection.disconnect(); connection = null
                if (fallbackOnConnectFail != null && !streamCancelled) {
                    onDone(fallbackOnConnectFail())
                } else {
                    onDone(
                        ChatResult(
                            answer = answer.toString(),
                            source = "interrupted",
                            activities = seenActivities.toList(),
                            interrupted = !streamCancelled,
                            jobId = currentJobId,
                            lastEventId = lastSeenEventId,
                        )
                    )
                }
                return
            }
            streamOpened = true
            lastActivityMs.set(System.currentTimeMillis())
            maybeNotifyJobId(connection.getHeaderField("X-Magic-Job-Id").orEmpty().trim())

            val connForWatchdog = connection
            Thread({
                while (!completed.get() && !streamCancelled) {
                    try {
                        Thread.sleep(5_000L)
                    } catch (_: InterruptedException) {
                        break
                    }
                    if (completed.get() || streamCancelled) break
                    if (System.currentTimeMillis() - lastActivityMs.get() > sseKeepaliveTimeoutMs) {
                        try { connForWatchdog.disconnect() } catch (_: Exception) {}
                        break
                    }
                }
            }, "magic-sse-watchdog").apply { isDaemon = true }.start()

            var source = "desktop"
            var head = ""
            var tokenUsage: TokenUsage? = null
            var settledActivities: List<ChatTranscript.ActivityEvent> = emptyList()
            connection.inputStream.bufferedReader().use { reader ->
                while (true) {
                    val line = reader.readLine() ?: break
                    lastActivityMs.set(System.currentTimeMillis())
                    val parsedId = SseParser.parseEventIdLine(line)
                    if (parsedId != null) {
                        pendingEventId = parsedId
                        if (parsedId > lastSeenEventId) lastSeenEventId = parsedId
                        continue
                    }
                    if (SseParser.isKeepaliveComment(line)) continue
                    if (!line.startsWith("data:")) continue
                    val payload = line.substring(5).trim()
                    if (payload.isEmpty()) continue
                    val obj = try { JSONObject(payload) } catch (e: Exception) { continue }
                    val jid = obj.optString("job_id", "")
                    if (jid.isNotEmpty()) maybeNotifyJobId(jid)
                    val evId = obj.optInt("event_id", pendingEventId)
                    if (evId > lastSeenEventId) lastSeenEventId = evId

                    when (obj.optString("type")) {
                        "delta" -> {
                            val t = obj.optString("text")
                            if (t.isNotEmpty()) { answer.append(t); onDelta(t) }
                        }
                        "activity" -> {
                            val ev = ChatTranscript.ActivityEvent(
                                stage = obj.optString("stage", "tool"),
                                label = obj.optString("label", ""),
                                detail = obj.optString("detail", ""),
                                durationMs = obj.optDouble("duration_ms", 0.0),
                            )
                            seenActivities.add(ev)
                            onActivity(ev)
                        }
                        "approval_required" -> {
                            val parsed = parsePendingApproval(obj)
                            if (parsed.approvalId.isNotEmpty()) onApprovalRequired(parsed)
                        }
                        "approval_resolved" -> {
                            onApprovalResolved(obj)
                        }
                        "done" -> {
                            receivedDone = true
                            val full = obj.optString("answer", answer.toString())
                            answer = StringBuilder(full)
                            val s = obj.optString("source", "")
                            if (s.isNotEmpty() && s != "magic") source = s
                            val h = obj.optString("head", "")
                            if (h.isNotEmpty()) head = h
                            tokenUsage = parseTokenUsage(obj)
                            settledActivities = parseActivitySummary(obj).ifEmpty { seenActivities.toList() }
                        }
                    }
                }
            }
            completed.set(true)
            activeStream = null
            connection.disconnect(); connection = null
            if (streamCancelled) {
                onDone(
                    ChatResult(
                        answer = answer.toString(),
                        source = "stopped",
                        tokenUsage = tokenUsage,
                        head = head,
                        activities = seenActivities.toList(),
                        jobId = currentJobId,
                        lastEventId = lastSeenEventId,
                    )
                )
                return
            }
            if (!receivedDone) {
                onDone(
                    ChatResult(
                        answer = answer.toString(),
                        source = "interrupted",
                        tokenUsage = tokenUsage,
                        head = head,
                        activities = seenActivities.toList(),
                        interrupted = true,
                        jobId = currentJobId,
                        lastEventId = lastSeenEventId,
                    )
                )
                return
            }
            refreshCachedPersonaVoice(host, port, token) // keep away-mode voice current, same as chat()
            onDone(
                ChatResult(
                    answer = answer.toString(),
                    source = source,
                    tokenUsage = tokenUsage,
                    head = head,
                    activities = settledActivities.ifEmpty { seenActivities.toList() },
                    jobId = currentJobId,
                    lastEventId = lastSeenEventId,
                )
            )
        } catch (e: Exception) {
            completed.set(true)
            activeStream = null
            try { connection?.disconnect() } catch (_: Exception) {}
            if (streamCancelled) {
                // Stopping isn't a network failure: falling back would ask again.
                onDone(
                    ChatResult(
                        answer = answer.toString(),
                        source = "stopped",
                        activities = seenActivities.toList(),
                        jobId = currentJobId,
                        lastEventId = lastSeenEventId,
                    )
                )
            } else if (streamOpened || currentJobId.isNotEmpty() || answer.isNotEmpty() || fallbackOnConnectFail == null) {
                // Mid-stream network drop (e.g. Wi-Fi <-> 5G switch): preserve partial
                // streamed tokens + job_id/lastEventId cleanly so UI shows "Tap to retry".
                onDone(
                    ChatResult(
                        answer = answer.toString(),
                        source = "interrupted",
                        activities = seenActivities.toList(),
                        interrupted = true,
                        jobId = currentJobId,
                        lastEventId = lastSeenEventId,
                    )
                )
            } else {
                onDone(fallbackOnConnectFail())
            }
        }
    }

    private fun parseActivitySummary(obj: JSONObject): List<ChatTranscript.ActivityEvent> {
        val arr = obj.optJSONArray("activity_summary") ?: return emptyList()
        val out = mutableListOf<ChatTranscript.ActivityEvent>()
        for (i in 0 until arr.length()) {
            val item = arr.optJSONObject(i) ?: continue
            out.add(
                ChatTranscript.ActivityEvent(
                    stage = item.optString("stage", "tool"),
                    label = item.optString("label", ""),
                    detail = item.optString("detail", ""),
                    durationMs = item.optDouble("duration_ms", 0.0),
                )
            )
        }
        return out
    }

    private fun chatAway(message: String): ChatResult {
        val personaPrompt = prefs.getString("cached_persona_prompt", "") ?: ""

        if (!hasAnyNetwork()) {
            return ChatResult(
                "No network connection right now. Connect to Wi-Fi or mobile data to reach the desktop or Gemini.",
                "no-network",
            )
        }

        val geminiKey = prefs.getString("gemini_key", null)
        if (geminiKey.isNullOrBlank()) {
            return ChatResult(
                "Can't reach the desktop and no Gemini API key is set up. " +
                "Check that Tailscale is on, or add a Gemini API key in Settings.",
                "none-configured",
            )
        }

        return try {
            ChatResult(callGemini(geminiKey, personaPrompt, message), "gemini")
        } catch (e: Exception) {
            ChatResult("Couldn't get an answer from Gemini: ${e.message}", "error")
        }
    }

    /**
     * Fetches the full /status body (not just system_prompt, unlike
     * refreshCachedPersonaVoice) and caches it in prefs -- this is what
     * the hologram's getStatusJson() bridge call reads to label its 4
     * head-slots, and what ModelSettingsActivity reads to show a
     * model's current field values. Best-effort: returns null and
     * leaves any previously cached value in place on failure, same
     * "stale is better than blank" approach as the persona-voice cache.
     */
    fun fetchStatusRaw(): String? {
        val host = prefs.getString("host", null)
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null)
        if (host == null || port == 0 || token == null) return null

        return try {
            val url = URL("http://$host:$port/status")
            val connection = url.openConnection() as HttpURLConnection
            connection.requestMethod = "GET"
            connection.setRequestProperty("Authorization", "Bearer $token")
            connection.connectTimeout = 4_000
            connection.readTimeout = 8_000
            val text = connection.inputStream.bufferedReader().use { it.readText() }
            prefs.edit().putString("cached_status_json", text).apply()
            text
        } catch (e: Exception) {
            null
        }
    }

    /** Quick liveness probe for the "waking Magic" hint. Returns:
     *  READY   -- desktop reachable and the model is resident
     *  WARMING -- desktop reachable but the model isn't loaded yet
     *             (first message after a service restart -- a ~90s cold
     *             read of the GGUF off the HDD)
     *  UNKNOWN -- not paired, or the desktop didn't answer in time
     *             (don't show the hint; the normal path handles it) */
    enum class DesktopReadiness { READY, WARMING, UNKNOWN }

    fun desktopReadiness(): DesktopReadiness {
        val host = prefs.getString("host", null)
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null)
        if (host == null || port == 0 || token == null) return DesktopReadiness.UNKNOWN
        return try {
            val url = URL("http://$host:$port/status")
            val c = url.openConnection() as HttpURLConnection
            c.requestMethod = "GET"
            c.setRequestProperty("Authorization", "Bearer $token")
            c.connectTimeout = 3_000
            c.readTimeout = 6_000
            val json = JSONObject(c.inputStream.bufferedReader().use { it.readText() })
            if (json.optBoolean("model_loaded", true)) DesktopReadiness.READY
            else DesktopReadiness.WARMING
        } catch (e: Exception) {
            DesktopReadiness.UNKNOWN
        }
    }

    private fun refreshCachedPersonaVoice(host: String, port: Int, token: String) {
        try {
            val url = URL("http://$host:$port/status")
            val connection = url.openConnection() as HttpURLConnection
            connection.requestMethod = "GET"
            connection.setRequestProperty("Authorization", "Bearer $token")
            connection.connectTimeout = 3_000
            connection.readTimeout = 5_000
            val text = connection.inputStream.bufferedReader().use { it.readText() }
            val prompt = JSONObject(text).optString("system_prompt", "")
            prefs.edit().putString("cached_persona_prompt", prompt).apply()
        } catch (e: Exception) {
            // best-effort only -- an away-mode chat still works with
            // whatever was cached last, or with no persona flavor at all
        }
    }

    /** Backs the `/desktop <command>` and `/root <command>` slash
     * commands -- the only difference is `as_root`, which routes
     * through root_exec.run_as_root on the desktop (cached local sudo
     * password, never sent from the phone) instead of the plain
     * sandbox. Same admin-token gating as the Settings screen's
     * existing admin command box either way. */
    fun runCommand(command: String, asRoot: Boolean): AdminResult {
        val (host, port, adminToken) = adminCreds() ?: return AdminResult(false, adminCredsError())
        return try {
            val url = URL("http://$host:$port/admin/execute")
            val connection = url.openConnection() as HttpURLConnection
            connection.requestMethod = "POST"
            connection.setRequestProperty("Content-Type", "application/json")
            connection.setRequestProperty("X-Admin-Token", adminToken)
            connection.doOutput = true
            connection.connectTimeout = 8_000
            connection.readTimeout = 130_000

            val body = JSONObject().apply { put("command", command); put("as_root", asRoot) }
            OutputStreamWriter(connection.outputStream).use { it.write(body.toString()) }

            val responseCode = connection.responseCode
            val stream = if (responseCode in 200..299) connection.inputStream else connection.errorStream
            val json = JSONObject(stream.bufferedReader().use { it.readText() })

            if (responseCode !in 200..299) {
                AdminResult(false, json.optString("error", "HTTP $responseCode"))
            } else {
                val text = "exit ${json.optInt("exit_code")}\n${json.optString("stdout")}\n${json.optString("stderr")}".trim()
                AdminResult(json.optBoolean("ok"), text)
            }
        } catch (e: Exception) {
            AdminResult(false, "Couldn't reach desktop: ${e.message}")
        }
    }

    /** Backs the `/reboot confirm` slash command -- same endpoint and
     * NOPASSWD-scoped sudoers rule as Settings' existing "Reboot
     * Desktop" button, just reachable from the chat input too. */
    fun reboot(): AdminResult {
        val (host, port, adminToken) = adminCreds() ?: return AdminResult(false, adminCredsError())
        return try {
            val url = URL("http://$host:$port/admin/reboot")
            val connection = url.openConnection() as HttpURLConnection
            connection.requestMethod = "POST"
            connection.setRequestProperty("Content-Type", "application/json")
            connection.setRequestProperty("X-Admin-Token", adminToken)
            connection.doOutput = true
            connection.connectTimeout = 8_000
            connection.readTimeout = 15_000
            OutputStreamWriter(connection.outputStream).use { it.write("{}") }
            val responseCode = connection.responseCode
            if (responseCode in 200..299) {
                AdminResult(true, "Reboot triggered -- it should come back up and reconnect on its own if auto-start is set up.")
            } else {
                AdminResult(false, "Reboot failed (HTTP $responseCode)")
            }
        } catch (e: Exception) {
            // A connection drop here is actually the expected/good
            // outcome once the reboot really starts -- don't treat every
            // exception as a failure worth alarming over (same reasoning
            // as SettingsActivity.triggerReboot).
            AdminResult(true, "Reboot request sent.")
        }
    }

    /** Backs the `/updatecheck` slash command -- regular (non-admin) auth,
     * since this only reads pending package names + a public forum
     * thread, same as /status or /chat. */
    fun checkUpdates(): AdminResult {
        val host = prefs.getString("host", null)
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null)
        if (host == null || port == 0 || token == null) {
            return AdminResult(false, "Not paired with a desktop")
        }
        return try {
            val url = URL("http://$host:$port/update-check")
            val connection = url.openConnection() as HttpURLConnection
            connection.requestMethod = "GET"
            connection.setRequestProperty("Authorization", "Bearer $token")
            connection.connectTimeout = 8_000
            connection.readTimeout = 30_000

            val responseCode = connection.responseCode
            val stream = if (responseCode in 200..299) connection.inputStream else connection.errorStream
            val json = JSONObject(stream.bufferedReader().use { it.readText() })

            if (responseCode !in 200..299 || !json.optBoolean("ok")) {
                AdminResult(false, json.optString("error", "HTTP $responseCode"))
            } else {
                AdminResult(true, json.optString("summary"))
            }
        } catch (e: Exception) {
            AdminResult(false, "Couldn't reach desktop: ${e.message}")
        }
    }

    /** Lists the projects Magic has built on the desktop. Regular
     * token, read-only, home-only (the desktop's ~/Downloads isn't
     * reachable away from home). Returns (builds, errorOrNull). */
    /** POST /command -- runs a Magic command (/chat /skill /build /fix
     *  /model) on the desktop and returns its answer text. The desktop
     *  does the work; this is just the messenger. `thread` (optional)
     *  keeps this in one named conversation. */
    fun getControls(): Pair<JSONObject?, String?> {
        val host = prefs.getString("host", null) ?: return null to "Not paired with a desktop"
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return null to "Missing pairing token"
        if (port == 0) return null to "Invalid desktop port"
        return try {
            val c = (URL("http://$host:$port/controls").openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                setRequestProperty("Authorization", "Bearer $token")
                connectTimeout = 6_000
                readTimeout = 10_000
            }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val text = stream?.bufferedReader()?.use { it.readText() } ?: "{}"
            val json = JSONObject(text)
            if (code in 200..299) json to null
            else null to json.optString("error", "HTTP $code")
        } catch (e: Exception) {
            null to (e.message ?: e.javaClass.simpleName)
        }
    }

    fun postControls(patch: JSONObject): Pair<JSONObject?, String?> {
        val host = prefs.getString("host", null) ?: return null to "Not paired with a desktop"
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return null to "Missing pairing token"
        if (port == 0) return null to "Invalid desktop port"
        return try {
            val c = (URL("http://$host:$port/controls").openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                doOutput = true
                setRequestProperty("Authorization", "Bearer $token")
                setRequestProperty("Content-Type", "application/json")
                connectTimeout = 6_000
                readTimeout = 120_000
            }
            OutputStreamWriter(c.outputStream).use { it.write(patch.toString()) }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val text = stream?.bufferedReader()?.use { it.readText() } ?: "{}"
            val json = JSONObject(text)
            if (code in 200..299 && json.optBoolean("ok", true)) json to null
            else null to json.optString("error", "HTTP $code")
        } catch (e: Exception) {
            null to (e.message ?: e.javaClass.simpleName)
        }
    }

    fun command(cmd: String, args: String, thread: String? = null): String {
        val host = prefs.getString("host", null)
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null)
        if (host == null || port == 0 || token == null) return "Not paired with a desktop."
        return try {
            val url = URL("http://$host:$port/command")
            val c = url.openConnection() as HttpURLConnection
            c.requestMethod = "POST"
            c.doOutput = true
            c.setRequestProperty("Authorization", "Bearer $token")
            c.setRequestProperty("Content-Type", "application/json")
            c.connectTimeout = 8_000
            c.readTimeout = 480_000
            val body = JSONObject().put("cmd", cmd.trim().removePrefix("/")).put("args", args.trim())
            if (thread != null) body.put("thread", thread)
            c.outputStream.use { it.write(body.toString().toByteArray()) }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val json = JSONObject(stream.bufferedReader().use { it.readText() })
            json.optString("answer", json.optString("error", "no response"))
        } catch (e: Exception) {
            "Couldn't reach desktop: ${e.message}"
        }
    }

    data class ProfileResult(
        val ok: Boolean = false,
        val text: String? = null,
        val version: String? = null,
        val conflictText: String? = null,
        val error: String? = null,
    )

    /** GET /profile -- How Mickey Likes Things, plus its version. */
    fun getProfile(): ProfileResult {
        val host = prefs.getString("host", null) ?: return ProfileResult(error = "Not paired with the desktop yet.")
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return ProfileResult(error = "Not paired with the desktop yet.")
        return try {
            val c = (URL("http://$host:$port/profile").openConnection() as HttpURLConnection)
            c.setRequestProperty("Authorization", "Bearer $token")
            c.connectTimeout = 5_000; c.readTimeout = 10_000
            val code = c.responseCode
            if (code !in 200..299) return ProfileResult(error = "Desktop answered HTTP $code.")
            val j = JSONObject(c.inputStream.bufferedReader().use { it.readText() })
            ProfileResult(ok = true, text = j.optString("text"), version = j.optString("version"))
        } catch (e: Exception) {
            ProfileResult(error = "Couldn't reach desktop: ${e.message}")
        }
    }

    /** PUT /profile. A 409 means the file changed since `version`; the
     *  desktop's current text comes back in conflictText. */
    fun putProfile(text: String, version: String): ProfileResult {
        val host = prefs.getString("host", null) ?: return ProfileResult(error = "Not paired with the desktop yet.")
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return ProfileResult(error = "Not paired with the desktop yet.")
        return try {
            val c = (URL("http://$host:$port/profile").openConnection() as HttpURLConnection)
            c.requestMethod = "PUT"; c.doOutput = true
            c.setRequestProperty("Authorization", "Bearer $token")
            c.setRequestProperty("Content-Type", "application/json")
            c.connectTimeout = 5_000; c.readTimeout = 10_000
            c.outputStream.use {
                it.write(JSONObject().put("text", text).put("version", version).toString().toByteArray())
            }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val j = try {
                JSONObject(stream?.bufferedReader()?.use { it.readText() } ?: "{}")
            } catch (e: Exception) { JSONObject() }
            when (code) {
                in 200..299 -> ProfileResult(ok = true, version = j.optString("version"))
                409 -> ProfileResult(conflictText = j.optString("text"), version = j.optString("version"))
                413 -> ProfileResult(error = "That's too long to save.")
                else -> ProfileResult(error = "Desktop answered HTTP $code.")
            }
        } catch (e: Exception) {
            ProfileResult(error = "Couldn't reach desktop: ${e.message}")
        }
    }

    data class GuardResult(val report: String? = null, val error: String? = null)

    /** S2/S3: POST /guard/phone with a snapshot, GET /guard/desktop, or
     *  POST /guard/<which>/accept. All answer {"report": ...} or {"message": ...}. */
    private fun guardCall(path: String, method: String, body: JSONObject? = null): GuardResult {
        val host = prefs.getString("host", null) ?: return GuardResult(error = "Not paired with the desktop yet.")
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return GuardResult(error = "Not paired with the desktop yet.")
        return try {
            val c = (URL("http://$host:$port$path").openConnection() as HttpURLConnection)
            c.requestMethod = method
            c.setRequestProperty("Authorization", "Bearer $token")
            c.connectTimeout = 5_000; c.readTimeout = 60_000
            if (body != null) {
                c.doOutput = true
                c.setRequestProperty("Content-Type", "application/json")
                c.outputStream.use { it.write(body.toString().toByteArray()) }
            }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val j = try { JSONObject(stream?.bufferedReader()?.use { it.readText() } ?: "{}") } catch (e: Exception) { JSONObject() }
            if (code !in 200..299) return GuardResult(error = j.optString("error").ifEmpty { "Desktop answered HTTP $code." })
            GuardResult(report = j.optString("report").ifEmpty { j.optString("message") })
        } catch (e: Exception) {
            GuardResult(error = "Couldn't reach desktop: ${e.message}")
        }
    }

    fun postPhoneGuard(snapshot: JSONObject) = guardCall("/guard/phone", "POST", snapshot)
    fun getDesktopGuard() = guardCall("/guard/desktop", "GET")
    fun acceptGuard(which: String) = guardCall("/guard/$which/accept", "POST", JSONObject())
    fun postAppops(ops: JSONObject, hours: Int = 24) =
        guardCall("/guard/appops", "POST", JSONObject().put("ops", ops).put("hours", hours))

    data class ConversationInfo(val id: String, val title: String, val updated: Double)

    data class MemoryItem(val text: String, val kind: String, val section: String)

    /** GET /memory -- profile items + learned notes. Returns (items, errorOrNull). */
    fun listMemory(): Pair<List<MemoryItem>, String?> {
        val host = prefs.getString("host", null) ?: return Pair(emptyList(), "Not paired with a desktop")
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return Pair(emptyList(), "Not paired with a desktop")
        return try {
            val c = (URL("http://$host:$port/memory").openConnection() as HttpURLConnection)
            c.setRequestProperty("Authorization", "Bearer $token")
            c.connectTimeout = 5_000; c.readTimeout = 8_000
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val j = JSONObject(stream?.bufferedReader()?.use { it.readText() } ?: "{}")
            if (code !in 200..299) return Pair(emptyList(), j.optString("error", "HTTP $code"))
            val arr = j.optJSONArray("items") ?: JSONArray()
            val out = ArrayList<MemoryItem>(arr.length())
            for (i in 0 until arr.length()) {
                val o = arr.getJSONObject(i)
                out.add(MemoryItem(o.optString("text"), o.optString("kind", "note"), o.optString("section", "Memory")))
            }
            Pair(out, null)
        } catch (e: Exception) {
            Pair(emptyList(), "Couldn't reach desktop: ${e.message}")
        }
    }

    /** POST /memory/forget -- remove one remembered item by text. */
    fun forgetMemory(text: String): Boolean {
        val host = prefs.getString("host", null) ?: return false
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return false
        return try {
            val c = (URL("http://$host:$port/memory/forget").openConnection() as HttpURLConnection)
            c.requestMethod = "POST"; c.doOutput = true
            c.setRequestProperty("Authorization", "Bearer $token")
            c.setRequestProperty("Content-Type", "application/json")
            c.connectTimeout = 5_000; c.readTimeout = 8_000
            c.outputStream.use { it.write(JSONObject().put("text", text).toString().toByteArray()) }
            val code = c.responseCode
            if (code !in 200..299) return false
            JSONObject(c.inputStream.bufferedReader().use { it.readText() }).optBoolean("ok", false)
        } catch (e: Exception) { false }
    }

    /** GET /conversations -- the recent-conversations list. */
    fun listConversations(): List<ConversationInfo> {
        val host = prefs.getString("host", null) ?: return emptyList()
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return emptyList()
        return try {
            val c = (URL("http://$host:$port/conversations").openConnection() as HttpURLConnection)
            c.setRequestProperty("Authorization", "Bearer $token")
            c.connectTimeout = 5_000; c.readTimeout = 8_000
            val arr = JSONObject(c.inputStream.bufferedReader().use { it.readText() })
                .optJSONArray("conversations") ?: JSONArray()
            (0 until arr.length()).map {
                val o = arr.getJSONObject(it)
                ConversationInfo(o.optString("id"), o.optString("title", "chat"), o.optDouble("updated"))
            }
        } catch (e: Exception) { emptyList() }
    }

    /** POST /conversations -- start a fresh thread, returns its id. */
    fun newConversation(): String? {
        val host = prefs.getString("host", null) ?: return null
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return null
        return try {
            val c = (URL("http://$host:$port/conversations").openConnection() as HttpURLConnection)
            c.requestMethod = "POST"; c.doOutput = true
            c.setRequestProperty("Authorization", "Bearer $token")
            c.setRequestProperty("Content-Type", "application/json")
            c.outputStream.use { it.write("{}".toByteArray()) }
            JSONObject(c.inputStream.bufferedReader().use { it.readText() }).optString("thread").ifEmpty { null }
        } catch (e: Exception) { null }
    }

    /** GET the command list (name + help) for the "/" autocomplete.
     *  Best-effort -- returns the built-in list if the desktop is
     *  unreachable so autocomplete still works offline. */
    fun commandList(): List<Pair<String, String>> {
        val builtin = listOf(
            "chat" to "Talk to Magic",
            "skill" to "Add or improve a Magic skill",
            "profile" to "How Mickey likes things",
            "build" to "Build a script / project / app on the desktop",
            "fix" to "Magic improves its own harness",
            "model" to "Pick / inspect the base model",
            "builds" to "List / fetch desktop builds",
        )
        val host = prefs.getString("host", null) ?: return builtin
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return builtin
        return try {
            val url = URL("http://$host:$port/command")
            val c = url.openConnection() as HttpURLConnection
            c.requestMethod = "POST"
            c.doOutput = true
            c.setRequestProperty("Authorization", "Bearer $token")
            c.setRequestProperty("Content-Type", "application/json")
            c.connectTimeout = 5_000
            c.readTimeout = 5_000
            c.outputStream.use { it.write(JSONObject().put("cmd", "").toString().toByteArray()) }
            val json = JSONObject(c.inputStream.bufferedReader().use { it.readText() })
            val arr = json.optJSONArray("commands") ?: return builtin
            val out = ArrayList<Pair<String, String>>()
            for (i in 0 until arr.length()) {
                val o = arr.getJSONObject(i)
                out.add(o.optString("name") to o.optString("help"))
            }
            (out + builtin.filter { b -> out.none { it.first == b.first } })
        } catch (e: Exception) {
            builtin
        }
    }

    fun listBuilds(): Pair<List<BuildInfo>, String?> {
        val host = prefs.getString("host", null)
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null)
        if (host == null || port == 0 || token == null) {
            return Pair(emptyList(), "Not paired with a desktop")
        }
        return try {
            val url = URL("http://$host:$port/builds")
            val connection = url.openConnection() as HttpURLConnection
            connection.requestMethod = "GET"
            connection.setRequestProperty("Authorization", "Bearer $token")
            connection.connectTimeout = 8_000
            connection.readTimeout = 15_000

            val code = connection.responseCode
            val stream = if (code in 200..299) connection.inputStream else connection.errorStream
            val raw = stream?.bufferedReader()?.use { it.readText() }.orEmpty()
            if (code !in 200..299) {
                val parsedErr = BuildsJsonParser.parseBuildsListResponse(raw).second
                return Pair(emptyList(), parsedErr ?: "HTTP $code")
            }
            val (out, err) = BuildsJsonParser.parseBuildsListResponse(raw)
            Pair(out, err)
        } catch (e: Exception) {
            Pair(emptyList(), "Couldn't reach desktop: ${e.message}")
        }
    }

    /** Deletes a single marked desktop build via `DELETE /builds/{buildId}`. */
    fun deleteBuild(buildId: String): BuildsClearResult {
        val host = prefs.getString("host", null)
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null)
        if (host == null || port == 0 || token == null) {
            return BuildsClearResult(ok = false, error = "Not paired with a desktop")
        }
        return try {
            val safe = URLEncoder.encode(buildId, "UTF-8")
            val url = URL("http://$host:$port/builds/$safe")
            val connection = url.openConnection() as HttpURLConnection
            connection.requestMethod = "DELETE"
            connection.setRequestProperty("Authorization", "Bearer $token")
            connection.connectTimeout = 8_000
            connection.readTimeout = 20_000

            val code = connection.responseCode
            val stream = if (code in 200..299) connection.inputStream else connection.errorStream
            val raw = stream?.bufferedReader()?.use { it.readText() }.orEmpty()
            BuildsJsonParser.parseMutationResponse(raw, httpOk = code in 200..299, httpCode = code)
        } catch (e: Exception) {
            BuildsClearResult(ok = false, error = "Couldn't reach desktop: ${e.message}")
        }
    }

    /** Bulk-clears desktop builds via `POST /builds/clear` (`keep_latest = true/false`). */
    fun clearBuilds(keepLatest: Boolean): BuildsClearResult {
        val host = prefs.getString("host", null)
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null)
        if (host == null || port == 0 || token == null) {
            return BuildsClearResult(ok = false, error = "Not paired with a desktop")
        }
        return try {
            val url = URL("http://$host:$port/builds/clear")
            val connection = url.openConnection() as HttpURLConnection
            connection.requestMethod = "POST"
            connection.setRequestProperty("Authorization", "Bearer $token")
            connection.setRequestProperty("Content-Type", "application/json")
            connection.connectTimeout = 8_000
            connection.readTimeout = 30_000
            connection.doOutput = true

            val body = """{"keep_latest":${if (keepLatest) "true" else "false"}}"""
            connection.outputStream.bufferedWriter().use { it.write(body) }

            val code = connection.responseCode
            val stream = if (code in 200..299) connection.inputStream else connection.errorStream
            val raw = stream?.bufferedReader()?.use { it.readText() }.orEmpty()
            BuildsJsonParser.parseMutationResponse(raw, httpOk = code in 200..299, httpCode = code)
        } catch (e: Exception) {
            BuildsClearResult(ok = false, error = "Couldn't reach desktop: ${e.message}")
        }
    }

    /** Deletes stale downloaded `.apk` / cached build files stored inside Magic's
     * own `cacheDir` and `getExternalFilesDir(null)` on the phone. Returns bytes freed. */
    fun clearLocalBuildCache(): Long {
        var freed = 0L
        fun sweepDir(dir: File?, onlyApk: Boolean) {
            val children = dir?.listFiles() ?: return
            for (f in children) {
                try {
                    if (f.isFile) {
                        val isTarget = if (onlyApk) {
                            f.name.endsWith(".apk", ignoreCase = true)
                        } else {
                            true
                        }
                        if (isTarget) {
                            val sz = f.length().coerceAtLeast(0L)
                            if (f.delete()) freed += sz
                        }
                    } else if (f.isDirectory && f.name == "builds") {
                        sweepDir(f, onlyApk = false)
                    }
                } catch (_: Exception) {
                }
            }
        }
        sweepDir(File(appContext.cacheDir, "builds"), onlyApk = false)
        sweepDir(appContext.cacheDir, onlyApk = true)
        try {
            sweepDir(appContext.getExternalFilesDir(null), onlyApk = true)
        } catch (_: Exception) {
        }
        return freed
    }

    /** Downloads a build and streams it into `dest` (e.g. a Storage
     * Access Framework OutputStream the user picked). `raw=true` asks
     * for the single file itself instead of a zip. Returns an error
     * string, or null on success. Caller owns/closes `dest`. */
    fun downloadBuild(name: String, dest: OutputStream, raw: Boolean = false): String? {
        val host = prefs.getString("host", null)
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null)
        if (host == null || port == 0 || token == null) return "Not paired with a desktop"
        return try {
            val safe = URLEncoder.encode(name, "UTF-8")
            val url = URL("http://$host:$port/builds/$safe" + if (raw) "?raw=1" else "")
            val connection = url.openConnection() as HttpURLConnection
            connection.requestMethod = "GET"
            connection.setRequestProperty("Authorization", "Bearer $token")
            connection.connectTimeout = 8_000
            connection.readTimeout = 120_000

            val code = connection.responseCode
            if (code !in 200..299) {
                val err = connection.errorStream?.bufferedReader()?.use { it.readText() }.orEmpty()
                return try {
                    JSONObject(err).optString("error", "HTTP $code")
                } catch (_: Exception) {
                    "HTTP $code"
                }
            }
            connection.inputStream.use { input -> input.copyTo(dest) }
            null
        } catch (e: Exception) {
            "Download failed: ${e.message}"
        }
    }

    /** Downloads a single-file build (an .apk) straight into the app's
     * cache so it can be handed to the system installer. Returns the
     * File on success or null on failure. `filename` is the server's
     * single_file name. */
    fun downloadBuildToCache(name: String, filename: String): File? {
        val dir = File(appContext.cacheDir, "builds").apply { mkdirs() }
        // clear old staged builds so the cache dir doesn't grow
        dir.listFiles()?.forEach { it.delete() }
        val out = File(dir, filename.ifBlank { "$name.bin" })
        val err = out.outputStream().use { downloadBuild(name, it, raw = true) }
        return if (err == null && out.length() > 0) out else { out.delete(); null }
    }

    /** Backs the `/fix <path> <problem> confirm` slash command -- Magic
     * fixing something on the desktop that ISN'T its own code, using its
     * own registered models end to end. Long timeout: this involves real
     * model generation plus a compile/verify check, not an instant response. */
    fun scriptFix(path: String, problem: String, verifyCommand: String? = null): AdminResult {
        val (host, port, adminToken) = adminCreds() ?: return AdminResult(false, adminCredsError())
        return try {
            val url = URL("http://$host:$port/admin/script-edit")
            val connection = url.openConnection() as HttpURLConnection
            connection.requestMethod = "POST"
            connection.setRequestProperty("Content-Type", "application/json")
            connection.setRequestProperty("X-Admin-Token", adminToken)
            connection.doOutput = true
            connection.connectTimeout = 8_000
            connection.readTimeout = 310_000

            val body = JSONObject().apply {
                put("path", path)
                put("problem", problem)
                if (!verifyCommand.isNullOrBlank()) put("verify_command", verifyCommand)
            }
            OutputStreamWriter(connection.outputStream).use { it.write(body.toString()) }

            val responseCode = connection.responseCode
            val stream = if (responseCode in 200..299) connection.inputStream else connection.errorStream
            val json = JSONObject(stream.bufferedReader().use { it.readText() })

            if (responseCode !in 200..299 || !json.optBoolean("ok")) {
                AdminResult(false, json.optString("error", "HTTP $responseCode"))
            } else if (json.optBoolean("applied", false)) {
                AdminResult(true, "Applied. Backup: ${json.optString("backup_path")}\n\n${json.optString("diff")}")
            } else {
                AdminResult(true, json.optString("reason", json.optString("message", "No changes applied.")))
            }
        } catch (e: Exception) {
            AdminResult(false, "Couldn't reach desktop: ${e.message}")
        }
    }

    /** Backs the `/snapshots` slash command. */
    fun listSnapshots(): AdminResult {
        val (host, port, adminToken) = adminCreds() ?: return AdminResult(false, adminCredsError())
        return try {
            val url = URL("http://$host:$port/admin/snapshots")
            val connection = url.openConnection() as HttpURLConnection
            connection.requestMethod = "GET"
            connection.setRequestProperty("X-Admin-Token", adminToken)
            connection.connectTimeout = 8_000
            connection.readTimeout = 30_000

            val responseCode = connection.responseCode
            val stream = if (responseCode in 200..299) connection.inputStream else connection.errorStream
            val json = JSONObject(stream.bufferedReader().use { it.readText() })

            if (responseCode !in 200..299 || !json.optBoolean("ok")) {
                AdminResult(false, json.optString("error", "HTTP $responseCode"))
            } else {
                val snapshots = json.optJSONArray("snapshots")
                if (snapshots == null || snapshots.length() == 0) {
                    AdminResult(true, "No snapshots found.")
                } else {
                    val lines = (0 until snapshots.length()).joinToString("\n") { i ->
                        val s = snapshots.getJSONObject(i)
                        "  ${s.optString("number")}  ${s.optString("date")}  ${s.optString("description")}"
                    }
                    AdminResult(true, lines)
                }
            }
        } catch (e: Exception) {
            AdminResult(false, "Couldn't reach desktop: ${e.message}")
        }
    }

    /** Backs the `/rollback <number> confirm` slash command -- stages
     * the BTRFS rollback and reboots the desktop, per snapshots.rollback_to. */
    fun rollback(number: String): AdminResult {
        val (host, port, adminToken) = adminCreds() ?: return AdminResult(false, adminCredsError())
        return try {
            val url = URL("http://$host:$port/admin/rollback")
            val connection = url.openConnection() as HttpURLConnection
            connection.requestMethod = "POST"
            connection.setRequestProperty("Content-Type", "application/json")
            connection.setRequestProperty("X-Admin-Token", adminToken)
            connection.doOutput = true
            connection.connectTimeout = 8_000
            connection.readTimeout = 90_000

            val body = JSONObject().apply { put("number", number) }
            OutputStreamWriter(connection.outputStream).use { it.write(body.toString()) }

            val responseCode = connection.responseCode
            val stream = if (responseCode in 200..299) connection.inputStream else connection.errorStream
            val json = JSONObject(stream.bufferedReader().use { it.readText() })

            val ok = responseCode in 200..299 && json.optBoolean("ok")
            AdminResult(ok, json.optString(if (ok) "message" else "error", "HTTP $responseCode"))
        } catch (e: Exception) {
            AdminResult(false, "Couldn't reach desktop: ${e.message}")
        }
    }

    /** Backs the `/edit <goal> confirm` slash command -- the "just tell
     * it in the app" path onto self_improve.run_self_edit on the
     * desktop: propose a patch, run it through the two-reviewer gate
     * (local + gemini), and only apply if both approve (compile-checked,
     * auto-reverted on failure, committed to git if it lands). Same
     * admin-token gate as every other slash command here, since this is
     * the one that actually rewrites Magic's own source. Long read
     * timeout on purpose -- propose + review + apply is several
     * sequential model calls, not a quick call. */
    fun selfEdit(goal: String, runTests: Boolean): AdminResult {
        val (host, port, adminToken) = adminCreds() ?: return AdminResult(false, adminCredsError())
        return try {
            val url = URL("http://$host:$port/admin/self-edit")
            val connection = url.openConnection() as HttpURLConnection
            connection.requestMethod = "POST"
            connection.setRequestProperty("Content-Type", "application/json")
            connection.setRequestProperty("X-Admin-Token", adminToken)
            connection.doOutput = true
            connection.connectTimeout = 8_000
            connection.readTimeout = 600_000

            val body = JSONObject().apply { put("goal", goal); put("run_tests", runTests) }
            OutputStreamWriter(connection.outputStream).use { it.write(body.toString()) }

            val responseCode = connection.responseCode
            val stream = if (responseCode in 200..299) connection.inputStream else connection.errorStream
            val json = JSONObject(stream.bufferedReader().use { it.readText() })

            if (responseCode !in 200..299) {
                AdminResult(false, json.optString("error", "HTTP $responseCode"))
            } else {
                val applied = json.optBoolean("applied")
                val committed = json.optBoolean("committed")
                val text = when {
                    applied && committed -> "Applied and committed: ${json.optString("commit_message")}\n" +
                        "Files changed: ${json.optJSONArray("files_changed")}"
                    applied -> "Applied but NOT committed -- ${json.optString("warning")}"
                    else -> "NOT applied -- ${json.optString("reason")}"
                }
                AdminResult(applied, text)
            }
        } catch (e: Exception) {
            AdminResult(false, "Couldn't reach desktop: ${e.message}")
        }
    }

    private fun adminCreds(): Triple<String, Int, String>? {
        val host = prefs.getString("host", null)
        val port = prefs.getInt("port", 0)
        val adminToken = prefs.getString("admin_token", null)
        if (host == null || port == 0 || adminToken.isNullOrBlank()) return null
        return Triple(host, port, adminToken)
    }

    private fun adminCredsError(): String {
        val host = prefs.getString("host", null)
        val port = prefs.getInt("port", 0)
        if (host == null || port == 0) return "Not paired with a desktop"
        return "Set the admin token in Settings first"
    }

    /** Save a good (prompt, reply) turn to the desktop's passive LoRA exemplar collector. */
    fun saveExemplar(
        prompt: String,
        reply: String,
        head: String = "",
        source: String = "desktop",
        mode: String = "chat",
    ): DatasetSaveResult {
        val host = prefs.getString("host", null)
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null)
        if (host == null || port == 0 || token == null) {
            return DatasetSaveResult(ok = false, error = "Not paired with a desktop")
        }
        return try {
            val c = (URL("http://$host:$port/dataset/exemplar").openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                setRequestProperty("Content-Type", "application/json")
                setRequestProperty("Authorization", "Bearer $token")
                doOutput = true
                connectTimeout = 5_000
                readTimeout = 15_000
            }
            val body = JSONObject()
                .put("prompt", prompt)
                .put("reply", reply)
                .put("head", head)
                .put("source", source)
                .put("mode", mode)
            OutputStreamWriter(c.outputStream).use { it.write(body.toString()) }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val json = JSONObject(stream?.bufferedReader()?.use { it.readText() } ?: "{}")
            if (code !in 200..299 || !json.optBoolean("ok", false)) {
                DatasetSaveResult(ok = false, error = json.optString("error", "HTTP $code"))
            } else {
                DatasetSaveResult(
                    ok = true,
                    duplicate = json.optBoolean("duplicate", false),
                    totalExemplars = json.optInt("total_exemplars", 0),
                )
            }
        } catch (e: Exception) {
            DatasetSaveResult(ok = false, error = "Couldn't reach desktop: ${e.message}")
        }
    }

    private fun parseTokenUsage(json: JSONObject): TokenUsage? {
        val u = json.optJSONObject("conversation_usage") ?: return null
        return TokenUsage(
            promptTokens = u.optInt("prompt_tokens", 0),
            completionTokens = u.optInt("completion_tokens", 0),
            totalTokens = u.optInt("total_tokens", 0),
        )
    }

    private data class DesktopReply(
        val answer: String,
        val usage: TokenUsage?,
        val head: String = "",
        val activities: List<ChatTranscript.ActivityEvent> = emptyList(),
    )

    private fun postToDesktop(
        host: String,
        port: Int,
        token: String,
        message: String,
        pendingSync: JSONArray? = null,
        threadId: String? = null,
        attachmentIds: List<String> = emptyList(),
    ): DesktopReply {
        val url = URL("http://$host:$port/chat")
        val connection = url.openConnection() as HttpURLConnection
        connection.requestMethod = "POST"
        connection.setRequestProperty("Content-Type", "application/json")
        connection.setRequestProperty("Authorization", "Bearer $token")
        connection.doOutput = true
        connection.connectTimeout = desktopConnectTimeoutMs
        connection.readTimeout = desktopReadTimeoutMs

        val body = JSONObject().apply {
            put("message", message)
            put("token", token)
            if (!threadId.isNullOrBlank()) {
                put("thread", threadId)
            }
            if (attachmentIds.isNotEmpty()) {
                put("attachment_ids", JSONArray(attachmentIds))
            }
            if (pendingSync != null && pendingSync.length() > 0) {
                put("pending_sync", pendingSync)
            }
        }
        OutputStreamWriter(connection.outputStream).use { it.write(body.toString()) }

        val responseCode = connection.responseCode
        val stream = if (responseCode in 200..299) connection.inputStream else connection.errorStream
        val json = JSONObject(stream.bufferedReader().use { it.readText() })

        if (responseCode == 409 && json.optString("busy") == "zoids_battle") {
            // A Zoids battle owns the desktop GPU: show the server's busy note
            // instead of throwing, which would fall through to away-mode (cloud).
            return DesktopReply(json.optString("error", "Zoids battle is running"), null, "zoids")
        }
        if (responseCode !in 200..299) {
            throw RuntimeException(json.optString("error", "HTTP $responseCode"))
        }
        return DesktopReply(
            json.optString("answer", "[empty response]"),
            parseTokenUsage(json),
            json.optString("head", ""),
            parseActivitySummary(json),
        )
    }

    private fun callGemini(apiKey: String, systemPrompt: String, message: String): String {
        val modelId = prefs.getString("gemini_model_id", null) ?: "gemini-2.5-flash"
        val url = URL("https://generativelanguage.googleapis.com/v1beta/models/$modelId:generateContent?key=$apiKey")
        val connection = url.openConnection() as HttpURLConnection
        connection.requestMethod = "POST"
        connection.setRequestProperty("Content-Type", "application/json")
        connection.doOutput = true
        connection.connectTimeout = 10_000
        connection.readTimeout = 60_000

        val body = JSONObject().apply {
            put("contents", org.json.JSONArray().put(
                JSONObject().apply {
                    put("parts", org.json.JSONArray().put(JSONObject().apply { put("text", message) }))
                }
            ))
            if (systemPrompt.isNotBlank()) {
                put("systemInstruction", JSONObject().apply {
                    put("parts", org.json.JSONArray().put(JSONObject().apply { put("text", systemPrompt) }))
                })
            }
            put("generationConfig", JSONObject().apply { put("maxOutputTokens", 1024) })
        }
        OutputStreamWriter(connection.outputStream).use { it.write(body.toString()) }

        val responseCode = connection.responseCode
        val stream = if (responseCode in 200..299) connection.inputStream else connection.errorStream
        val json = JSONObject(stream.bufferedReader().use { it.readText() })

        if (responseCode !in 200..299) {
            val errMsg = json.optJSONObject("error")?.optString("message") ?: "HTTP $responseCode"
            throw RuntimeException(errMsg)
        }

        val candidates = json.optJSONArray("candidates") ?: return "[empty response]"
        if (candidates.length() == 0) return "[empty response]"
        val parts = candidates.getJSONObject(0).optJSONObject("content")?.optJSONArray("parts")
        if (parts == null || parts.length() == 0) return "[empty response]"
        return parts.getJSONObject(0).optString("text", "[empty response]")
    }

    private fun requestDesktopRaw(
        method: String,
        path: String,
        body: JSONObject? = null,
        readTimeoutMs: Int = 15_000,
        requireOk: Boolean = true,
    ): Pair<String?, String?> {
        val host = prefs.getString("host", null) ?: return null to "Not paired with a desktop"
        val port = prefs.getInt("port", 0)
        val token = prefs.getString("token", null) ?: return null to "Missing pairing token"
        if (port == 0) return null to "Invalid desktop port"
        return try {
            val c = (URL("http://$host:$port$path").openConnection() as HttpURLConnection).apply {
                requestMethod = method
                setRequestProperty("Authorization", "Bearer $token")
                connectTimeout = desktopConnectTimeoutMs
                readTimeout = readTimeoutMs
                if (body != null) {
                    doOutput = true
                    setRequestProperty("Content-Type", "application/json")
                }
            }
            if (body != null) {
                OutputStreamWriter(c.outputStream).use { it.write(body.toString()) }
            }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val text = stream?.bufferedReader()?.use { it.readText() } ?: "{}"
            val (okFlag, errMsg) = ZoidsJsonParser.parseOkAndError(text)
            if (code in 200..299 && (okFlag || !requireOk)) text to null
            else null to errMsg.ifEmpty { "HTTP $code" }
        } catch (e: Exception) {
            null to (e.message ?: e.javaClass.simpleName)
        }
    }

    // ---------------------------------------------- cloud coding providers
    // The desktop stores keys (0600 vault) and only ever returns masked ones.

    fun getProviderKeys(): Pair<ProvidersSnapshot?, String?> {
        val (raw, err) = requestDesktopRaw("GET", "/providers/keys")
        if (raw == null) return null to err
        return ProviderKeysJsonParser.parseSnapshot(raw) to null
    }

    fun saveProviderKey(provider: String, apiKey: String?, model: String?): Pair<ProvidersSnapshot?, String?> {
        val body = JSONObject()
        if (!apiKey.isNullOrBlank()) body.put("api_key", apiKey.trim())
        if (!model.isNullOrBlank()) body.put("model", model.trim())
        val enc = URLEncoder.encode(provider, "UTF-8")
        val (raw, err) = requestDesktopRaw("POST", "/providers/keys/$enc", body)
        if (raw == null) return null to err
        return ProviderKeysJsonParser.parseSnapshot(raw) to null
    }

    fun clearProviderKey(provider: String): Pair<ProvidersSnapshot?, String?> {
        val enc = URLEncoder.encode(provider, "UTF-8")
        val (raw, err) = requestDesktopRaw("DELETE", "/providers/keys/$enc")
        if (raw == null) return null to err
        return ProviderKeysJsonParser.parseSnapshot(raw) to null
    }

    /** Tests the SAVED key, or [apiKey] if given (not stored). A failed test is still a result. */
    fun testProviderKey(provider: String, apiKey: String? = null): Pair<ProviderTestResult?, String?> {
        val body = JSONObject()
        if (!apiKey.isNullOrBlank()) body.put("api_key", apiKey.trim())
        val enc = URLEncoder.encode(provider, "UTF-8")
        val (raw, err) = requestDesktopRaw("POST", "/providers/keys/$enc/test", body,
            readTimeoutMs = 20_000, requireOk = false)
        if (raw == null) return null to err
        return ProviderKeysJsonParser.parseTestResult(raw) to null
    }

    fun setCodingConfig(mode: String? = null, provider: String? = null): Pair<ProvidersSnapshot?, String?> {
        val body = JSONObject()
        if (mode != null) body.put("mode", mode)
        if (provider != null) body.put("provider", provider)
        val (raw, err) = requestDesktopRaw("POST", "/providers/coding-config", body)
        if (raw == null) return null to err
        return ProviderKeysJsonParser.parseSnapshot(raw) to null
    }

    fun getBattleStatus(): Pair<BattleStatusSnapshot?, String?> {
        val (raw, err) = requestDesktopRaw("GET", "/battles/status")
        if (raw == null) return null to err
        return ZoidsJsonParser.parseBattleStatus(raw) to null
    }

    fun setBattlePause(mode: String): Pair<BattleStatusSnapshot?, String?> {
        val body = JSONObject().put("mode", mode)
        val (raw, err) = requestDesktopRaw("POST", "/battles/pause", body)
        if (raw == null) return null to err
        return ZoidsJsonParser.parseBattleStatus(raw) to null
    }

    // ---- Zoids on-demand battles (GET /zoids/status, POST schedule/start/stop)

    fun getZoidsStatus(): Pair<ZoidsLiveStatus?, String?> {
        val (raw, err) = requestDesktopRaw("GET", "/zoids/status")
        if (raw == null) return null to err
        return ZoidsJsonParser.parseZoidsStatus(raw) to null
    }

    fun setZoidsSchedule(enabled: Boolean): Pair<ZoidsLiveStatus?, String?> {
        val (raw, err) = requestDesktopRaw("POST", "/zoids/schedule", JSONObject().put("enabled", enabled))
        if (raw == null) return null to err
        return ZoidsJsonParser.parseZoidsStatus(raw) to null
    }

    fun startZoidsBattle(maxBouts: Int? = null): Pair<ZoidsLiveStatus?, String?> {
        val body = JSONObject()
        if (maxBouts != null) body.put("max_bouts", maxBouts)
        // Start unloads the GPU models first -- allow for that.
        val (raw, err) = requestDesktopRaw("POST", "/zoids/start", body, readTimeoutMs = 120_000)
        if (raw == null) return null to err
        return ZoidsJsonParser.parseZoidsStatus(raw) to null
    }

    fun stopZoidsBattle(): Pair<ZoidsLiveStatus?, String?> {
        // SIGTERM + up to 10s grace + SIGKILL + VRAM release wait.
        val (raw, err) = requestDesktopRaw("POST", "/zoids/stop", JSONObject(), readTimeoutMs = 45_000)
        if (raw == null) return null to err
        return ZoidsJsonParser.parseZoidsStatus(raw) to null
    }

    fun getSkills(status: String = "all", query: String = ""): Pair<SkillsListResult?, String?> {
        val encStatus = URLEncoder.encode(status, "UTF-8")
        val encQuery = URLEncoder.encode(query, "UTF-8")
        val (raw, err) = requestDesktopRaw("GET", "/skills?status=$encStatus&q=$encQuery")
        if (raw == null) return null to err
        return ZoidsJsonParser.parseSkillsList(raw) to null
    }

    fun scrapSkill(skillId: String): Pair<SkillsCounts?, String?> {
        val enc = URLEncoder.encode(skillId, "UTF-8")
        val (raw, err) = requestDesktopRaw("DELETE", "/skills/$enc")
        if (raw == null) return null to err
        return ZoidsJsonParser.parseMutationCounts(raw) to null
    }

    fun restoreSkill(skillId: String): Pair<SkillsCounts?, String?> {
        val enc = URLEncoder.encode(skillId, "UTF-8")
        val (raw, err) = requestDesktopRaw("POST", "/skills/$enc/restore", JSONObject())
        if (raw == null) return null to err
        return ZoidsJsonParser.parseMutationCounts(raw) to null
    }

    fun scrapFailedSkills(): Pair<Pair<Int, SkillsCounts>?, String?> {
        val (raw, err) = requestDesktopRaw("POST", "/skills/scrap-failed", JSONObject())
        if (raw == null) return null to err
        val count = ZoidsJsonParser.parseScrappedCount(raw)
        val counts = ZoidsJsonParser.parseMutationCounts(raw)
        return (count to counts) to null
    }

    fun createSkill(
        title: String,
        purpose: String,
        triggerWhen: String,
        stepsText: String,
        status: String = "active",
    ): Pair<Pair<SkillCardItem, SkillsCounts>?, String?> {
        val body = JSONObject().apply {
            put("title", title.trim())
            put("purpose", purpose.trim())
            put("trigger_when", triggerWhen.trim())
            put("steps", stepsText.trim())
            put("status", status.trim())
        }
        val (raw, err) = requestDesktopRaw("POST", "/skills", body)
        if (raw == null) return null to err
        return ZoidsJsonParser.parseCreatedSkill(raw) to null
    }
}
