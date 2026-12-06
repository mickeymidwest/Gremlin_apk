package com.gremlin.app.local

import android.content.SharedPreferences
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Normalizes a parsed JSON string field so JSON `null` or literal `"null"`
 * falls back cleanly instead of leaking `"null"` into UI status text.
 */
internal fun cleanJsonField(value: String?, isNullField: Boolean = false, fallback: String = ""): String {
    if (isNullField || value == null) return fallback
    return if (value.trim().equals("null", ignoreCase = true)) fallback else value
}

/**
 * Returns a JSON string field while treating JSON `null` (and literal `"null"`)
 * as absent, avoiding Android org.json.JSONObject.optString() returning `"null"`.
 */
fun JSONObject.optCleanString(key: String, fallback: String = ""): String {
    if (!has(key) || isNull(key)) return fallback
    return cleanJsonField(optString(key, fallback), isNullField = false, fallback = fallback)
}

/**
 * HTTP + SSE networking client for Private Mode (#80, #91, #92, #94, #95, #96).
 */
class PrivateApiClient(private val connPrefs: SharedPreferences) {

    enum class HealthState { UNKNOWN, GREEN, AMBER, RED }

    data class AdminHttpResult(val code: Int, val body: JSONObject?, val raw: String)

    @Volatile var offlineStealthMode: Boolean = false

    fun newMsgId(): String = java.util.UUID.randomUUID().toString()

    class StreamControl {
        val cancelled = AtomicBoolean(false)
        @Volatile var connection: HttpURLConnection? = null
        fun cancel() {
            cancelled.set(true)
            try { connection?.disconnect() } catch (_: Exception) {}
        }
    }

    private fun baseUrl(): String {
        val explicit = connPrefs.getString("server_url", "")?.trim().orEmpty().trimEnd('/')
        if (explicit.isNotEmpty()) return explicit
        val host = connPrefs.getString("host", null)?.trim().orEmpty()
        val port = connPrefs.getInt("port", 0)
        return if (host.isNotEmpty() && port > 0) "http://$host:$port" else ""
    }

    private fun token(): String =
        connPrefs.getString("token", null)?.takeIf { it.isNotEmpty() }
            ?: connPrefs.getString("chat_token", "")
            ?: ""

    fun serverUrl(): String = baseUrl()
    fun serverToken(): String = token()

    fun hasServerConfig(): Boolean = baseUrl().isNotEmpty()

    fun pingHealth(): HealthState {
        if (offlineStealthMode) return HealthState.RED
        val url = baseUrl()
        if (url.isEmpty()) return HealthState.RED
        val t0 = System.currentTimeMillis()
        return try {
            val c = (URL("$url/private/status").openConnection() as HttpURLConnection).apply {
                connectTimeout = 2500
                readTimeout = 2500
                val tok = token()
                if (tok.isNotEmpty()) setRequestProperty("Authorization", "Bearer $tok")
            }
            val code = c.responseCode
            c.disconnect()
            val dt = System.currentTimeMillis() - t0
            when {
                code !in 200..299 -> HealthState.RED
                dt > 1200L -> HealthState.AMBER
                else -> HealthState.GREEN
            }
        } catch (_: Exception) {
            HealthState.RED
        }
    }

    fun call(path: String, method: String, body: JSONObject?, readTimeoutMs: Int = 60_000): JSONObject? {
        if (offlineStealthMode) return null
        val url = baseUrl()
        if (url.isEmpty()) return null
        return try {
            val c = (URL(url + path).openConnection() as HttpURLConnection).apply {
                requestMethod = method
                connectTimeout = 10_000
                readTimeout = readTimeoutMs
                val tok = token()
                if (tok.isNotEmpty()) setRequestProperty("Authorization", "Bearer $tok")
                if (body != null) {
                    setRequestProperty("Content-Type", "application/json")
                    doOutput = true
                    outputStream.use { it.write(body.toString().toByteArray()) }
                }
            }
            val stream = if (c.responseCode in 200..299) c.inputStream else c.errorStream
            val text = stream?.bufferedReader()?.readText().orEmpty()
            c.disconnect()
            if (text.isNotEmpty()) JSONObject(text) else null
        } catch (_: Exception) {
            null
        }
    }

    fun callAdmin(
        path: String,
        method: String,
        body: JSONObject? = null,
        overrideAdminToken: String? = null,
        readTimeoutMs: Int = 30_000
    ): AdminHttpResult {
        if (offlineStealthMode) {
            return AdminHttpResult(0, null, "Offline stealth mode is enabled.")
        }
        val url = baseUrl()
        if (url.isEmpty()) {
            return AdminHttpResult(0, null, "No server URL configured.")
        }
        val admTok = (overrideAdminToken ?: connPrefs.getString("admin_token", "")).orEmpty().trim()
        return try {
            val c = (URL(url + path).openConnection() as HttpURLConnection).apply {
                requestMethod = method
                connectTimeout = 10_000
                readTimeout = readTimeoutMs
                val tok = token()
                if (tok.isNotEmpty()) setRequestProperty("Authorization", "Bearer $tok")
                if (admTok.isNotEmpty()) setRequestProperty("X-Admin-Token", admTok)
                if (body != null) {
                    setRequestProperty("Content-Type", "application/json")
                    doOutput = true
                    outputStream.use { it.write(body.toString().toByteArray(Charsets.UTF_8)) }
                } else if (method == "POST" || method == "PUT") {
                    setRequestProperty("Content-Type", "application/json")
                    doOutput = true
                    outputStream.use { it.write("{}".toByteArray(Charsets.UTF_8)) }
                }
            }
            val code = c.responseCode
            val stream = if (code in 200..299) c.inputStream else c.errorStream
            val text = stream?.bufferedReader()?.readText().orEmpty()
            c.disconnect()
            val parsed = try { if (text.isNotEmpty()) JSONObject(text) else null } catch (_: Exception) { null }
            AdminHttpResult(code, parsed, text)
        } catch (e: Exception) {
            AdminHttpResult(0, null, e.message ?: e.javaClass.simpleName)
        }
    }

    fun stream(
        path: String,
        body: JSONObject,
        control: StreamControl,
        onDelta: (String) -> Unit,
        onMeta: (JSONObject) -> Unit,
        onDone: (String, String?, JSONObject?) -> Unit
    ) {
        if (offlineStealthMode) {
            onDone("", "Send-Only Offline Stealth Mode is active (no PC calls sent).", null)
            return
        }
        val url = baseUrl()
        val tok = token()
        if (url.isEmpty()) {
            onDone("", "No server URL configured.", null)
            return
        }
        val isUnfiltered = body.optJSONObject("persona")?.optBoolean("unfiltered", false) == true ||
            body.optBoolean("unfiltered", false)
        val full = StringBuilder()
        var err: String? = null
        var doneObj: JSONObject? = null
        var doneEmitted = false
        try {
            val c = (URL(url + path).openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                connectTimeout = if (isUnfiltered) 25_000 else 15_000
                readTimeout = if (isUnfiltered) 420_000 else 300_000
                if (tok.isNotEmpty()) setRequestProperty("Authorization", "Bearer $tok")
                setRequestProperty("Content-Type", "application/json")
                setRequestProperty("Accept", "text/event-stream")
                doOutput = true
                outputStream.use { it.write(body.toString().toByteArray()) }
            }
            control.connection = c
            if (c.responseCode !in 200..299) {
                val errBody = c.errorStream?.bufferedReader()?.readText().orEmpty()
                val errMsg = try {
                    JSONObject(errBody).optCleanString("error").ifEmpty { "HTTP ${c.responseCode}" }
                } catch (_: Exception) { "HTTP ${c.responseCode}" }
                c.disconnect()
                onDone("", errMsg, null)
                return
            }
            c.inputStream.bufferedReader().use { br ->
                while (!control.cancelled.get()) {
                    val line = br.readLine() ?: break
                    if (!line.startsWith("data:")) continue
                    val payload = line.removePrefix("data:").trim()
                    if (payload.isEmpty()) continue
                    val ev = try { JSONObject(payload) } catch (_: Exception) { continue }
                    when (ev.optString("type")) {
                        "delta" -> {
                            val d = ev.optCleanString("text")
                            if (d.isNotEmpty()) {
                                full.append(d)
                                onDelta(d)
                            }
                        }
                        "done" -> {
                            doneObj = ev
                            val ans = ev.optCleanString("answer")
                            if (ans.isNotEmpty()) {
                                full.clear()
                                full.append(ans)
                            }
                            if (!ev.optBoolean("ok", true)) {
                                err = ev.optCleanString("error").ifEmpty { null }
                            }
                            doneEmitted = true
                            onDone(full.toString().trim(), err, doneObj)
                        }
                        "meta" -> {
                            onMeta(ev)
                        }
                    }
                }
            }
            try { c.disconnect() } catch (_: Exception) {}
            if (!doneEmitted) {
                val fallbackErr = if (control.cancelled.get()) null else (err ?: if (full.isEmpty()) "Stream ended before a reply arrived." else null)
                onDone(full.toString().trim(), fallbackErr, doneObj)
            }
        } catch (e: Exception) {
            if (!doneEmitted) {
                val partial = full.toString().trim()
                val errTxt = if (control.cancelled.get()) null else (e.message ?: e.javaClass.simpleName)
                onDone(partial, errTxt, doneObj)
            }
        }
    }
}
