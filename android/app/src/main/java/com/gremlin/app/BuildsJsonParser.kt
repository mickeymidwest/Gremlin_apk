package com.gremlin.app

import java.util.Locale

/**
 * Zero-dependency JSON parser and formatting helpers for `/builds`,
 * `DELETE /builds/{id}`, and `POST /builds/clear`, shared by `MagicClient`,
 * `BuildsActivity`, and plain JVM unit tests.
 */
object BuildsJsonParser {

    private fun extractNestedBlock(json: String, key: String, openChar: Char, closeChar: Char): String {
        val needle = "\"$key\""
        var idx = json.indexOf(needle)
        while (idx >= 0) {
            var p = idx + needle.length
            while (p < json.length && json[p].isWhitespace()) p++
            if (p < json.length && json[p] == ':') {
                p++
                while (p < json.length && json[p].isWhitespace()) p++
                if (p < json.length && json[p] == openChar) {
                    val end = SseParser.findMatchingBracket(json, p, openChar, closeChar)
                    if (end > p) return json.substring(p, end + 1)
                }
                return ""
            }
            idx = json.indexOf(needle, idx + needle.length)
        }
        return ""
    }

    private fun splitObjectArray(arrJson: String): List<String> {
        val out = ArrayList<String>()
        var i = 0
        while (i < arrJson.length) {
            if (arrJson[i] == '{') {
                val end = SseParser.findMatchingBracket(arrJson, i, '{', '}')
                if (end > i) {
                    out.add(arrJson.substring(i, end + 1))
                    i = end + 1
                    continue
                }
            }
            i++
        }
        return out
    }

    private fun parseStringArray(arrJson: String): List<String> {
        if (arrJson.isBlank()) return emptyList()
        val out = ArrayList<String>()
        var i = 0
        while (i < arrJson.length) {
            if (arrJson[i] == '"') {
                val sb = StringBuilder()
                i++
                while (i < arrJson.length) {
                    val c = arrJson[i]
                    if (c == '\\' && i + 1 < arrJson.length) {
                        val next = arrJson[i + 1]
                        when (next) {
                            '"', '\\', '/' -> sb.append(next)
                            'n' -> sb.append('\n')
                            'r' -> sb.append('\r')
                            't' -> sb.append('\t')
                            else -> sb.append(next)
                        }
                        i += 2
                        continue
                    }
                    if (c == '"') {
                        i++
                        break
                    }
                    sb.append(c)
                    i++
                }
                out.add(sb.toString())
                continue
            }
            i++
        }
        return out
    }

    fun parseBuildsArray(arrRaw: String): List<BuildInfo> {
        if (arrRaw.isBlank()) return emptyList()
        val objs = splitObjectArray(arrRaw)
        val out = ArrayList<BuildInfo>(objs.size)
        for (objStr in objs) {
            val f = SseParser.parseFlatObject(objStr)
            val name = f["name"] ?: f["id"] ?: continue
            if (name.isEmpty()) continue
            val id = (f["id"] ?: name).ifEmpty { name }
            out.add(
                BuildInfo(
                    name = name,
                    goal = f["goal"] ?: "",
                    sizeBytes = f["size_bytes"]?.toLongOrNull() ?: 0L,
                    fileCount = f["file_count"]?.toIntOrNull() ?: 0,
                    tooBig = f["too_big"] == "true",
                    singleFile = f["single_file"] ?: "",
                    id = id,
                    version = f["version"] ?: "",
                )
            )
        }
        return out
    }

    fun parseBuildsListResponse(rawJson: String): Pair<List<BuildInfo>, String?> {
        val top = SseParser.parseFlatObject(rawJson)
        val err = top["error"]?.takeIf { it.isNotEmpty() && it != "null" }
        if (err != null && top["builds"] == null && extractNestedBlock(rawJson, "builds", '[', ']').isEmpty()) {
            return emptyList<BuildInfo>() to err
        }
        val arrRaw = extractNestedBlock(rawJson, "builds", '[', ']')
        return parseBuildsArray(arrRaw) to null
    }

    fun parseMutationResponse(rawJson: String, httpOk: Boolean = true, httpCode: Int = 200): BuildsClearResult {
        val top = SseParser.parseFlatObject(rawJson)
        val okField = top["ok"]
        val ok = if (okField != null) okField == "true" else httpOk
        val err = top["error"]?.takeIf { it.isNotEmpty() && it != "null" }
            ?: if (!ok) "HTTP $httpCode" else null
        val deleted = parseStringArray(extractNestedBlock(rawJson, "deleted", '[', ']'))
        val deletedCount = top["deleted_count"]?.toIntOrNull() ?: deleted.size
        val freedBytes = top["freed_bytes"]?.toLongOrNull() ?: 0L
        val arrRaw = extractNestedBlock(rawJson, "builds", '[', ']')
        val builds = parseBuildsArray(arrRaw)
        val remaining = top["remaining"]?.toIntOrNull() ?: builds.size
        return BuildsClearResult(
            ok = ok,
            deleted = deleted,
            deletedCount = deletedCount,
            freedBytes = freedBytes,
            remaining = remaining,
            builds = builds,
            error = err,
        )
    }

    fun formatBytes(bytes: Long): String {
        val safe = bytes.coerceAtLeast(0L)
        return when {
            safe >= 1024L * 1024L * 1024L -> String.format(Locale.US, "%.2f GB", safe / (1024.0 * 1024.0 * 1024.0))
            safe >= 1024L * 1024L -> String.format(Locale.US, "%.1f MB", safe / (1024.0 * 1024.0))
            safe >= 1024L -> "${safe / 1024L} KB"
            else -> "$safe B"
        }
    }

    fun formatSummaryToast(result: BuildsClearResult, localFreedBytes: Long = 0L): String {
        val totalFreed = result.freedBytes + localFreedBytes.coerceAtLeast(0L)
        val count = result.deletedCount
        val noun = if (count == 1) "build" else "builds"
        return "Cleared $count $noun • Freed ${formatBytes(totalFreed)}"
    }
}
