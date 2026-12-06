package com.gremlin.app.local

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.SharedPreferences
import android.os.Handler
import android.os.Looper
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.security.KeyStore
import java.security.MessageDigest
import java.security.SecureRandom
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.SecretKeyFactory
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.IvParameterSpec
import javax.crypto.spec.PBEKeySpec
import javax.crypto.spec.SecretKeySpec

/**
 * Box-local security helpers for Private Mode (#32, #34, #38, #40):
 * - Android Keystore AES-GCM envelope wrapping sensitive SharedPreferences entries.
 * - PBKDF2-AES vault export/import.
 * - Failed-PIN exponential backoff tracking (pure Kotlin, unit-tested).
 * - 30-second clipboard auto-wipe.
 */
object PrivateCryptoVault {
    private const val KS_ALIAS = "gremlin_private_prefs_v1"
    private const val ENC_PREFIX = "enc_gcm_v1:"

    data class PinAttemptResult(
        val lockedRemainingMs: Long,
        val failedCount: Int,
        val triggeredLockout: Boolean
    )

    fun cooldownMsForFailures(failures: Int): Long {
        if (failures < 5) return 0L
        val exp = (failures - 5).coerceAtMost(5)
        return (5_000L shl exp).coerceAtMost(120_000L)
    }

    fun recordPinFailure(store: SharedPreferences, nowMs: Long = System.currentTimeMillis()): PinAttemptResult {
        val prevFails = store.getInt("pin_fail_count", 0) + 1
        val lockMs = cooldownMsForFailures(prevFails)
        val until = if (lockMs > 0L) nowMs + lockMs else 0L
        store.edit()
            .putInt("pin_fail_count", prevFails)
            .putLong("pin_lock_until", until)
            .apply()
        return PinAttemptResult(lockMs, prevFails, lockMs > 0L)
    }

    fun clearPinFailures(store: SharedPreferences) {
        store.edit().putInt("pin_fail_count", 0).putLong("pin_lock_until", 0L).apply()
    }

    fun remainingLockoutMs(store: SharedPreferences, nowMs: Long = System.currentTimeMillis()): Long {
        val until = store.getLong("pin_lock_until", 0L)
        return (until - nowMs).coerceAtLeast(0L)
    }

    fun sha256Hex(s: String): String =
        MessageDigest.getInstance("SHA-256").digest(s.toByteArray(Charsets.UTF_8)).joinToString("") { "%02x".format(it) }

    fun hashPin(pin: String): String = sha256Hex("magic_pv:" + pin.trim())

    fun matchesPin(pin: String, storedHash: String?): Boolean {
        val raw = pin.trim()
        if (raw.isEmpty() || storedHash.isNullOrEmpty()) return false
        return sha256Hex("magic_pv:" + raw) == storedHash || sha256Hex(raw) == storedHash
    }

    private fun getOrCreateKeystoreKey(): SecretKey? = try {
        val ks = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        val existing = ks.getKey(KS_ALIAS, null) as? SecretKey
        if (existing != null) existing
        else {
            val kg = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
            kg.init(
                KeyGenParameterSpec.Builder(
                    KS_ALIAS,
                    KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT
                )
                    .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                    .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                    .setKeySize(256)
                    .build()
            )
            kg.generateKey()
        }
    } catch (_: Exception) {
        null
    }

    fun putProtectedString(store: SharedPreferences, key: String, value: String) {
        val wrapped = try {
            val sk = getOrCreateKeystoreKey()
            if (sk != null) {
                val c = Cipher.getInstance("AES/GCM/NoPadding")
                c.init(Cipher.ENCRYPT_MODE, sk)
                val iv = c.iv
                val ct = c.doFinal(value.toByteArray(Charsets.UTF_8))
                val packed = Base64.encodeToString(iv + ct, Base64.NO_WRAP)
                ENC_PREFIX + packed
            } else value
        } catch (_: Exception) {
            value
        }
        store.edit().putString(key, wrapped).apply()
    }

    fun getProtectedString(store: SharedPreferences, key: String, default: String = ""): String {
        val raw = store.getString(key, null) ?: return default
        if (!raw.startsWith(ENC_PREFIX)) return raw
        return try {
            val sk = getOrCreateKeystoreKey() ?: return default
            val bytes = Base64.decode(raw.removePrefix(ENC_PREFIX), Base64.DEFAULT)
            if (bytes.size < 13) return default
            val iv = bytes.copyOfRange(0, 12)
            val ct = bytes.copyOfRange(12, bytes.size)
            val c = Cipher.getInstance("AES/GCM/NoPadding")
            c.init(Cipher.DECRYPT_MODE, sk, GCMParameterSpec(128, iv))
            String(c.doFinal(ct), Charsets.UTF_8)
        } catch (_: Exception) {
            default
        }
    }

    fun deriveAesKey(pass: String, salt: ByteArray): SecretKeySpec {
        val factory = SecretKeyFactory.getInstance("PBKDF2WithHmacSHA256")
        val spec = PBEKeySpec(pass.toCharArray(), salt, 50_000, 256)
        return SecretKeySpec(factory.generateSecret(spec).encoded, "AES")
    }

    fun encryptVaultBlob(pass: String, plaintextJson: String): String {
        val salt = ByteArray(16).also { SecureRandom().nextBytes(it) }
        val iv = ByteArray(16).also { SecureRandom().nextBytes(it) }
        val key = deriveAesKey(pass, salt)
        val c = Cipher.getInstance("AES/CBC/PKCS5Padding")
        c.init(Cipher.ENCRYPT_MODE, key, IvParameterSpec(iv))
        val ct = c.doFinal(plaintextJson.toByteArray(Charsets.UTF_8))
        return """{"v":1,"salt":"${Base64.encodeToString(salt, Base64.NO_WRAP)}","iv":"${Base64.encodeToString(iv, Base64.NO_WRAP)}","ct":"${Base64.encodeToString(ct, Base64.NO_WRAP)}"}"""
    }

    fun decryptVaultBlob(pass: String, saltB64: String, ivB64: String, ctB64: String): String {
        val salt = Base64.decode(saltB64, Base64.DEFAULT)
        val iv = Base64.decode(ivB64, Base64.DEFAULT)
        val ct = Base64.decode(ctB64, Base64.DEFAULT)
        val key = deriveAesKey(pass, salt)
        val c = Cipher.getInstance("AES/CBC/PKCS5Padding")
        c.init(Cipher.DECRYPT_MODE, key, IvParameterSpec(iv))
        return String(c.doFinal(ct), Charsets.UTF_8)
    }

    private var clearClipboardRunnable: Runnable? = null

    fun copyWithAutoClear(
        context: Context,
        label: String,
        text: String,
        delayMs: Long = 30_000L,
        onCleared: (() -> Unit)? = null
    ) {
        val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
        cm.setPrimaryClip(ClipData.newPlainText(label, text))
        val h = Handler(Looper.getMainLooper())
        clearClipboardRunnable?.let { h.removeCallbacks(it) }
        val r = Runnable {
            try {
                if (android.os.Build.VERSION.SDK_INT >= 28) {
                    cm.clearPrimaryClip()
                } else {
                    cm.setPrimaryClip(ClipData.newPlainText("", ""))
                }
                onCleared?.invoke()
            } catch (_: Exception) {}
        }
        clearClipboardRunnable = r
        h.postDelayed(r, delayMs)
    }

    /** Local unlock audit log keeping last 20 attempts (#176). */
    fun recordUnlockAttempt(store: SharedPreferences, method: String, success: Boolean, nowMs: Long = System.currentTimeMillis()) {
        val raw = store.getString("unlock_audit_log", "").orEmpty()
        val lines = raw.split('\n').filter { it.isNotBlank() }.takeLast(19).toMutableList()
        val sdf = java.text.SimpleDateFormat("MM-dd HH:mm", java.util.Locale.US)
        val status = if (success) "OK" else "FAIL"
        lines.add("${sdf.format(java.util.Date(nowMs))} · $method · $status")
        store.edit().putString("unlock_audit_log", lines.joinToString("\n")).apply()
    }

    fun getAuditLog(store: SharedPreferences): List<String> =
        store.getString("unlock_audit_log", "").orEmpty()
            .split('\n').filter { it.isNotBlank() }.asReversed()

    fun clearAuditLog(store: SharedPreferences) {
        store.edit().remove("unlock_audit_log").apply()
    }

    /** Self-destruct Panic PIN (#177). Stored hashed, separate from normal PIN. */
    fun setWipePin(store: SharedPreferences, wipePin: String) {
        val p = wipePin.trim()
        if (p.isEmpty()) store.edit().remove("wipe_pin_hash").apply()
        else store.edit().putString("wipe_pin_hash", hashPin(p)).apply()
    }

    fun hasWipePin(store: SharedPreferences): Boolean = !store.getString("wipe_pin_hash", null).isNullOrEmpty()

    fun isWipePin(store: SharedPreferences, candidate: String): Boolean {
        val stored = store.getString("wipe_pin_hash", null) ?: return false
        return matchesPin(candidate, stored)
    }

    fun wipeAllLocalData(ctx: Context, store: SharedPreferences) {
        try {
            store.edit().clear().apply()
            val dirs = listOf(
                java.io.File(ctx.filesDir, "private_pics"),
                java.io.File(ctx.filesDir, "private_avatars"),
                java.io.File(ctx.filesDir, "daily_backups")
            )
            dirs.forEach { it.deleteRecursively() }
            java.io.File(ctx.filesDir, "private_crash.log").delete()
        } catch (_: Exception) {}
    }

    /** Auto daily rolling roster backup in app-private storage (keeps last 3, #140). */
    fun maybeRunDailyBackup(ctx: Context, store: SharedPreferences, rosterJson: String, nowMs: Long = System.currentTimeMillis()) {
        if (rosterJson.length <= 2) return
        val last = store.getLong("last_daily_backup_ms", 0L)
        if (nowMs - last < 20L * 3600_000L) return
        try {
            val dir = java.io.File(ctx.filesDir, "daily_backups").apply { mkdirs() }
            val stamp = java.text.SimpleDateFormat("yyyyMMdd-HHmm", java.util.Locale.US).format(java.util.Date(nowMs))
            java.io.File(dir, "roster-$stamp.json").writeText(rosterJson)
            val all = (dir.listFiles() ?: emptyArray()).sortedBy { it.name }
            if (all.size > 3) all.take(all.size - 3).forEach { it.delete() }
            store.edit().putLong("last_daily_backup_ms", nowMs).apply()
        } catch (_: Exception) {}
    }

    fun listDailyBackups(ctx: Context): List<java.io.File> {
        val dir = java.io.File(ctx.filesDir, "daily_backups")
        if (!dir.exists()) return emptyList()
        return (dir.listFiles() ?: emptyArray()).filter { it.isFile }.sortedByDescending { it.name }
    }

    /** Encrypted active session phone mirror for crash/restart recovery (#187). */
    fun saveMirrorSession(store: SharedPreferences, personaJson: String, turnsJson: String, sceneState: String, mood: String) {
        val obj = org.json.JSONObject().apply {
            put("ts", System.currentTimeMillis())
            put("persona", personaJson)
            put("turns", turnsJson)
            put("scene_state", sceneState)
            put("mood", mood)
        }
        putProtectedString(store, "mirror_session", obj.toString())
    }

    fun loadMirrorSession(store: SharedPreferences): org.json.JSONObject? {
        val raw = getProtectedString(store, "mirror_session", "")
        if (raw.isEmpty()) return null
        return try { org.json.JSONObject(raw) } catch (_: Exception) { null }
    }

    fun clearMirrorSession(store: SharedPreferences) {
        store.edit().remove("mirror_session").apply()
    }

    private const val KEY_SAVED_CONVERSATIONS = "saved_conversations_v1"

    enum class LoadStatus { OK, NOT_FOUND, PASSPHRASE_REQUIRED, WRONG_PASSPHRASE }

    data class LoadedAppConversation(
        val status: LoadStatus,
        val record: org.json.JSONObject? = null
    )

    fun conversationSlug(raw: String): String =
        raw.trim().lowercase()
            .replace(Regex("[^a-z0-9]+"), "-")
            .trim('-')
            .ifEmpty { "chat" }

    fun appConversationId(personaName: String, title: String): String {
        val pSlug = if (personaName.isBlank()) "_" else conversationSlug(personaName)
        return "$pSlug::${conversationSlug(title)}"
    }

    private fun readSavedConversationsArray(store: SharedPreferences): org.json.JSONArray {
        val raw = getProtectedString(store, KEY_SAVED_CONVERSATIONS, "[]")
        if (raw.isBlank()) return org.json.JSONArray()
        return try { org.json.JSONArray(raw) } catch (_: Exception) { org.json.JSONArray() }
    }

    /** Save or update an encrypted app-side conversation snapshot tied to its persona. */
    fun saveAppConversation(
        store: SharedPreferences,
        record: org.json.JSONObject,
        passphrase: String = ""
    ): Boolean {
        val title = record.optString("title", "").trim()
        if (title.isEmpty()) return false
        val personaName = record.optString("persona_name", "").trim()
        val id = record.optString("id", "").trim().ifEmpty { appConversationId(personaName, title) }
        val turnsArr = record.optJSONArray("turns") ?: org.json.JSONArray()
        val nowMs = record.optLong("saved_at", System.currentTimeMillis())

        val stored = org.json.JSONObject().apply {
            put("id", id)
            put("title", title)
            put("slug", conversationSlug(title))
            put("persona_name", personaName)
            put("persona_index", record.optInt("persona_index", -1))
            put("tags", record.optJSONArray("tags") ?: org.json.JSONArray())
            put("turn_count", turnsArr.length())
            put("saved_at", nowMs)
            put("sealed", passphrase.isNotEmpty())
        }

        val sensitiveKeys = listOf(
            "turns", "persona", "scene_state", "mood", "tension",
            "want", "ambient", "arc", "chips", "meta"
        )
        if (passphrase.isNotEmpty()) {
            val payload = org.json.JSONObject()
            for (k in sensitiveKeys) {
                if (record.has(k) && !record.isNull(k)) payload.put(k, record.get(k))
            }
            stored.put("sealed_blob", encryptVaultBlob(passphrase, payload.toString()))
        } else {
            for (k in sensitiveKeys) {
                if (record.has(k) && !record.isNull(k)) stored.put(k, record.get(k))
            }
        }

        val existing = readSavedConversationsArray(store)
        val merged = ArrayList<org.json.JSONObject>(existing.length() + 1)
        merged.add(stored)
        for (i in 0 until existing.length()) {
            val ob = existing.optJSONObject(i) ?: continue
            val exId = ob.optString("id", "")
            val sameId = exId.isNotEmpty() && exId == id
            val sameTitlePersona = ob.optString("title", "").equals(title, ignoreCase = true) &&
                ob.optString("persona_name", "").equals(personaName, ignoreCase = true)
            if (!sameId && !sameTitlePersona) merged.add(ob)
        }
        merged.sortByDescending { it.optLong("saved_at", 0L) }
        val out = org.json.JSONArray()
        merged.forEach { out.put(it) }
        putProtectedString(store, KEY_SAVED_CONVERSATIONS, out.toString())
        return true
    }

    /** List app-side saved conversation summaries, newest first, optionally filtered by query. */
    fun listAppConversations(store: SharedPreferences, query: String = ""): List<org.json.JSONObject> {
        val q = query.trim().lowercase()
        val arr = readSavedConversationsArray(store)
        val items = ArrayList<org.json.JSONObject>(arr.length())
        for (i in 0 until arr.length()) {
            val ob = arr.optJSONObject(i) ?: continue
            val title = ob.optString("title", "").trim()
            val pName = ob.optString("persona_name", "").trim()
            val tagsArr = ob.optJSONArray("tags") ?: org.json.JSONArray()
            val tagMatch = (0 until tagsArr.length()).any {
                tagsArr.optString(it, "").lowercase().contains(q)
            }
            if (q.isNotEmpty() && !title.lowercase().contains(q) &&
                !pName.lowercase().contains(q) && !tagMatch
            ) {
                continue
            }
            items.add(org.json.JSONObject().apply {
                put("id", ob.optString("id", ""))
                put("title", title)
                put("slug", ob.optString("slug", conversationSlug(title)))
                put("persona_name", pName)
                put("persona_index", ob.optInt("persona_index", -1))
                put("tags", tagsArr)
                put("turns", ob.optInt("turn_count", ob.optJSONArray("turns")?.length() ?: 0))
                put("saved_at", ob.optLong("saved_at", 0L))
                put("sealed", ob.optBoolean("sealed", false))
                put("source", "app")
            })
        }
        items.sortByDescending { it.optLong("saved_at", 0L) }
        return items
    }

    /** Load a full app-side saved conversation by id or title, decrypting if sealed. */
    fun loadAppConversation(
        store: SharedPreferences,
        idOrTitle: String,
        passphrase: String = "",
        personaNameHint: String = ""
    ): LoadedAppConversation {
        val target = idOrTitle.trim()
        if (target.isEmpty()) return LoadedAppConversation(LoadStatus.NOT_FOUND)
        val arr = readSavedConversationsArray(store)
        var match: org.json.JSONObject? = null
        for (i in 0 until arr.length()) {
            val ob = arr.optJSONObject(i) ?: continue
            if (ob.optString("id", "") == target) {
                match = ob
                break
            }
        }
        if (match == null) {
            val hint = personaNameHint.trim()
            val tSlug = conversationSlug(target)
            for (i in 0 until arr.length()) {
                val ob = arr.optJSONObject(i) ?: continue
                val titleEq = ob.optString("title", "").equals(target, ignoreCase = true) ||
                    ob.optString("slug", "") == tSlug
                if (!titleEq) continue
                if (hint.isNotEmpty() && ob.optString("persona_name", "").equals(hint, ignoreCase = true)) {
                    match = ob
                    break
                }
                if (match == null) match = ob
            }
        }
        val found = match ?: return LoadedAppConversation(LoadStatus.NOT_FOUND)
        val copy = org.json.JSONObject(found.toString())
        if (!copy.optBoolean("sealed", false)) {
            return LoadedAppConversation(LoadStatus.OK, copy)
        }
        if (passphrase.isEmpty()) {
            return LoadedAppConversation(LoadStatus.PASSPHRASE_REQUIRED)
        }
        val blobRaw = copy.optString("sealed_blob", "")
        if (blobRaw.isEmpty()) return LoadedAppConversation(LoadStatus.WRONG_PASSPHRASE)
        return try {
            val env = org.json.JSONObject(blobRaw)
            val plain = decryptVaultBlob(
                passphrase,
                env.getString("salt"),
                env.getString("iv"),
                env.getString("ct")
            )
            val payload = org.json.JSONObject(plain)
            val keys = payload.keys()
            while (keys.hasNext()) {
                val k = keys.next()
                copy.put(k, payload.get(k))
            }
            copy.remove("sealed_blob")
            LoadedAppConversation(LoadStatus.OK, copy)
        } catch (_: Exception) {
            LoadedAppConversation(LoadStatus.WRONG_PASSPHRASE)
        }
    }

    /** Delete an app-side saved conversation by id or title. */
    fun deleteAppConversation(store: SharedPreferences, idOrTitle: String): Boolean {
        val target = idOrTitle.trim()
        if (target.isEmpty()) return false
        val tSlug = conversationSlug(target)
        val arr = readSavedConversationsArray(store)
        val kept = org.json.JSONArray()
        var removed = false
        for (i in 0 until arr.length()) {
            val ob = arr.optJSONObject(i) ?: continue
            val isMatch = ob.optString("id", "") == target ||
                ob.optString("title", "").equals(target, ignoreCase = true) ||
                ob.optString("slug", "") == tSlug
            if (isMatch) {
                removed = true
            } else {
                kept.put(ob)
            }
        }
        if (removed) putProtectedString(store, KEY_SAVED_CONVERSATIONS, kept.toString())
        return removed
    }
}
