package com.gremlin.app

/**
 * Zero-dependency parsers for the desktop's cloud coding provider routes
 * (`/providers/keys`, `/providers/keys/{p}/test`, `/providers/coding-config`)
 * so the Settings card and plain JVM unit tests share the same logic without
 * Android's `org.json` stubs. The desktop only ever sends MASKED keys.
 */
data class ProviderKeyInfo(
    val provider: String,
    val label: String,
    val configured: Boolean,
    val maskedKey: String,
    val model: String,
    val defaultModel: String,
    val source: String,
)

data class CloudCodingConfig(
    val mode: String = "off",
    val provider: String = "auto",
    val allowZoids: Boolean = false,
)

data class ProvidersSnapshot(
    val providers: Map<String, ProviderKeyInfo>,
    val config: CloudCodingConfig,
)

data class ProviderTestResult(
    val ok: Boolean,
    val statusCode: Int?,
    val latencyMs: Double?,
    val balanceUsd: Double?,
    val detail: String,
    val error: String,
)

object ProviderKeysJsonParser {

    /** First `"key": { ... }` object block anywhere in [json], or "". */
    internal fun extractObject(json: String, key: String): String {
        val needle = "\"$key\""
        var idx = json.indexOf(needle)
        while (idx >= 0) {
            var p = idx + needle.length
            while (p < json.length && json[p].isWhitespace()) p++
            if (p < json.length && json[p] == ':') {
                p++
                while (p < json.length && json[p].isWhitespace()) p++
                if (p < json.length && json[p] == '{') {
                    val end = SseParser.findMatchingBracket(json, p, '{', '}')
                    if (end > p) return json.substring(p, end + 1)
                }
            }
            idx = json.indexOf(needle, idx + needle.length)
        }
        return ""
    }

    private fun str(f: Map<String, String>, key: String, def: String = ""): String {
        val v = f[key] ?: return def
        return if (v == "null") def else v
    }

    fun parseProviderInfo(name: String, block: String): ProviderKeyInfo {
        val f = if (block.isNotEmpty()) SseParser.parseFlatObject(block) else emptyMap()
        return ProviderKeyInfo(
            provider = str(f, "provider", name),
            label = str(f, "label", name.replaceFirstChar { it.uppercase() }),
            configured = f["configured"] == "true",
            maskedKey = str(f, "masked_key"),
            model = str(f, "model"),
            defaultModel = str(f, "default_model"),
            source = str(f, "source", "none"),
        )
    }

    fun parseConfig(rawJson: String): CloudCodingConfig {
        val block = extractObject(rawJson, "cloud_coding_config")
        if (block.isEmpty()) return CloudCodingConfig()
        val f = SseParser.parseFlatObject(block)
        return CloudCodingConfig(
            mode = str(f, "mode", "off"),
            provider = str(f, "provider", "auto"),
            allowZoids = f["allow_zoids"] == "true",
        )
    }

    fun parseSnapshot(rawJson: String, known: List<String> = listOf("venice")): ProvidersSnapshot {
        val providersBlock = extractObject(rawJson, "providers")
        val map = LinkedHashMap<String, ProviderKeyInfo>()
        for (name in known) {
            val b = if (providersBlock.isNotEmpty()) extractObject(providersBlock, name) else ""
            if (b.isNotEmpty()) map[name] = parseProviderInfo(name, b)
        }
        return ProvidersSnapshot(map, parseConfig(rawJson))
    }

    fun parseTestResult(rawJson: String): ProviderTestResult {
        val f = SseParser.parseFlatObject(rawJson)
        return ProviderTestResult(
            ok = f["ok"] == "true",
            statusCode = f["status_code"]?.toIntOrNull(),
            latencyMs = f["latency_ms"]?.toDoubleOrNull(),
            balanceUsd = f["balance_usd"]?.toDoubleOrNull(),
            detail = str(f, "detail"),
            error = str(f, "error"),
        )
    }

    /** Status pill text for a provider row. */
    fun statusPill(info: ProviderKeyInfo?): String = when {
        info == null || !info.configured -> "Not set"
        info.source == "env" -> "Env · ${info.maskedKey}"
        else -> "Saved · ${info.maskedKey}"
    }

    /** One-line inline result under a provider row after Test. */
    fun testSummary(r: ProviderTestResult): String {
        val parts = ArrayList<String>()
        parts.add(if (r.ok) "✓ ${r.detail.ifEmpty { "key accepted" }}" else "✗ ${r.error.ifEmpty { r.detail.ifEmpty { "failed" } }}")
        r.balanceUsd?.let { parts.add(String.format(java.util.Locale.US, "$%.2f", it)) }
        r.latencyMs?.let { parts.add("${it.toInt()} ms") }
        if (!r.ok && r.statusCode != null && r.error.isEmpty()) parts.add("HTTP ${r.statusCode}")
        return parts.joinToString(" · ")
    }

    /** UI label <-> wire value for the Coding Assist mode selector. */
    val MODE_LABELS = linkedMapOf("off" to "Off", "review_only" to "Review Only", "assist" to "Review + Escalate")
    val PROVIDER_LABELS = linkedMapOf("auto" to "Auto", "venice" to "Venice")
}
