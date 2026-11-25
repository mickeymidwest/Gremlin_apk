package com.gremlin.app

/**
 * Zero-dependency JSON parsers for `/battles/status` and `/skills` so both
 * Android runtime (`MagicClient`) and plain JVM unit tests execute the same
 * parsing logic without relying on Android `org.json` stubs.
 */
object ZoidsJsonParser {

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

    private fun optNullableString(fields: Map<String, String>, key: String): String? {
        val v = fields[key] ?: return null
        if (v == "null" || v.isEmpty()) return null
        return v
    }

    private fun optNullableDouble(fields: Map<String, String>, key: String): Double? {
        val v = fields[key] ?: return null
        if (v == "null") return null
        return v.toDoubleOrNull()
    }

    fun parseBattleStatus(rawJson: String): BattleStatusSnapshot {
        val top = SseParser.parseFlatObject(rawJson)
        val lrRaw = extractNestedBlock(rawJson, "last_run", '{', '}')
        val lr = if (lrRaw.isNotEmpty()) SseParser.parseFlatObject(lrRaw) else emptyMap()
        return BattleStatusSnapshot(
            paused = top["paused"] == "true",
            mode = top["mode"] ?: "active",
            pausedUntil = optNullableString(top, "paused_until"),
            reason = top["reason"] ?: "",
            lastDigest = top["last_digest"] ?: "",
            boutsAttempted = lr["bouts_attempted"]?.toIntOrNull() ?: 0,
            boutsPassed = lr["bouts_passed"]?.toIntOrNull() ?: 0,
            passRate = optNullableDouble(lr, "pass_rate"),
            firstTryPasses = lr["first_try_passes"]?.toIntOrNull() ?: 0,
            repairedPasses = lr["repaired_passes"]?.toIntOrNull() ?: 0,
            verifiedExemplars = top["verified_exemplars"]?.toIntOrNull() ?: 0,
        )
    }

    fun parseSkillsCounts(rawCountsObj: String): SkillsCounts {
        if (rawCountsObj.isBlank()) return SkillsCounts(0, 0, 0, 0, 0)
        val c = SseParser.parseFlatObject(rawCountsObj)
        return SkillsCounts(
            all = c["all"]?.toIntOrNull() ?: 0,
            passed = c["passed"]?.toIntOrNull() ?: 0,
            failed = c["failed"]?.toIntOrNull() ?: 0,
            draft = c["draft"]?.toIntOrNull() ?: 0,
            trashed = c["trashed"]?.toIntOrNull() ?: 0,
        )
    }

    fun parseSkillsList(rawJson: String): SkillsListResult {
        val countsRaw = extractNestedBlock(rawJson, "counts", '{', '}')
        val counts = parseSkillsCounts(countsRaw)
        val itemsRaw = extractNestedBlock(rawJson, "items", '[', ']')
        val objStrings = if (itemsRaw.isNotEmpty()) splitObjectArray(itemsRaw) else emptyList()
        val items = ArrayList<SkillCardItem>(objStrings.size)
        for (objStr in objStrings) {
            val f = SseParser.parseFlatObject(objStr)
            items.add(
                SkillCardItem(
                    id = f["id"] ?: "",
                    filename = f["filename"] ?: "",
                    title = f["title"] ?: "",
                    status = f["status"] ?: "draft",
                    rawStatus = f["raw_status"] ?: "",
                    category = f["category"] ?: "general",
                    passCount = f["pass_count"]?.toIntOrNull() ?: 0,
                    failCount = f["fail_count"]?.toIntOrNull() ?: 0,
                    score = optNullableDouble(f, "score"),
                    chars = f["chars"]?.toIntOrNull() ?: 0,
                    updatedAt = f["updated_at"]?.toDoubleOrNull() ?: 0.0,
                    preview = f["preview"] ?: "",
                    content = f["content"] ?: "",
                )
            )
        }
        return SkillsListResult(counts = counts, items = items)
    }

    fun parseMutationCounts(rawJson: String): SkillsCounts {
        val countsRaw = extractNestedBlock(rawJson, "counts", '{', '}')
        return parseSkillsCounts(countsRaw)
    }

    fun parseOkAndError(rawJson: String): Pair<Boolean, String> {
        val f = SseParser.parseFlatObject(rawJson)
        val ok = f["ok"] != "false"
        val err = f["error"] ?: ""
        return ok to err
    }

    fun parseScrappedCount(rawJson: String): Int {
        val f = SseParser.parseFlatObject(rawJson)
        return f["scrapped_count"]?.toIntOrNull() ?: 0
    }

    fun parseCreatedSkill(rawJson: String): Pair<SkillCardItem, SkillsCounts> {
        val counts = parseMutationCounts(rawJson)
        val skillRaw = extractNestedBlock(rawJson, "skill", '{', '}')
        val f = if (skillRaw.isNotEmpty()) SseParser.parseFlatObject(skillRaw) else emptyMap()
        val item = SkillCardItem(
            id = f["id"] ?: "",
            filename = f["filename"] ?: "",
            title = f["title"] ?: "",
            status = f["status"] ?: "passed",
            rawStatus = f["raw_status"] ?: "active",
            category = f["category"] ?: "general",
            passCount = f["pass_count"]?.toIntOrNull() ?: 0,
            failCount = f["fail_count"]?.toIntOrNull() ?: 0,
            score = optNullableDouble(f, "score"),
            chars = f["chars"]?.toIntOrNull() ?: 0,
            updatedAt = f["updated_at"]?.toDoubleOrNull() ?: 0.0,
            preview = f["preview"] ?: "",
            content = f["content"] ?: "",
        )
        return item to counts
    }
}
