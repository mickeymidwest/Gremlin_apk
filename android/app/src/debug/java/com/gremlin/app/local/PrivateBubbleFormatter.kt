package com.gremlin.app.local

import android.graphics.Color
import android.graphics.Typeface
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.style.BackgroundColorSpan
import android.text.style.ForegroundColorSpan
import android.text.style.StyleSpan
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.nio.charset.StandardCharsets
import java.util.zip.CRC32
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

/**
 * Pure formatting, typography, search highlighting, export, and validation
 * utilities for Private Mode (#11-20, #60, #63, #66, #88).
 */
object PrivateBubbleFormatter {

    /** Normalize smart/curly phone keyboard quotes into ASCII straight quotes before YAML submission. */
    fun normalizeYamlSmartQuotes(raw: String): String = raw
        .replace('\u201C', '"')
        .replace('\u201D', '"')
        .replace('\u2018', '\'')
        .replace('\u2019', '\'')

    /** Pure display formatting for Markdown headings/bold and trailing OOC notes (no slop/word enforcement). */
    fun cleanModelLeaks(raw: String, extraBannedCsv: String = ""): String {
        if (raw.isEmpty()) return ""
        var t = raw.trim()
        t = t.replace(Regex("(?m)^\\s*#{1,4}\\s+"), "")
        t = t.replace(Regex("\\*\\*([^*\n]+)\\*\\*"), "$1")
        t = t.replace(Regex("(?is)(?:\\n+|\\s+)(?:\\((?:end of scene|ooc|note)[^)]*\\)|---\\s*(?:note|ooc)\\s*:.*|ooc\\s*:[^\\n]*)$"), "")
        return t.trim()
    }

    fun normalizeTypography(raw: String, smartTypography: Boolean, extraBannedCsv: String = ""): String {
        val cleaned = cleanModelLeaks(raw, extraBannedCsv)
        if (!smartTypography || cleaned.isEmpty()) return cleaned
        val out = StringBuilder(cleaned.length)
        var i = 0
        while (i < cleaned.length) {
            if (i + 1 < cleaned.length && cleaned[i] == '-' && cleaned[i + 1] == '-') {
                out.append('\u2014')
                i += 2
                continue
            }
            val ch = cleaned[i]
            if (ch == '"') {
                val prev = if (i > 0) cleaned[i - 1] else ' '
                val opening = prev.isWhitespace() || prev == '(' || prev == '[' || prev == '\u2014' || prev == '*'
                out.append(if (opening) '\u201c' else '\u201d')
            } else {
                out.append(ch)
            }
            i++
        }
        return out.toString()
    }

    fun relativeTimeLabel(tsMs: Long, nowMs: Long = System.currentTimeMillis()): String {
        if (tsMs <= 0L) return ""
        val sec = ((nowMs - tsMs) / 1000L).coerceAtLeast(0L)
        return when {
            sec < 45L -> "just now"
            sec < 3600L -> "${sec / 60L}m ago"
            sec < 86_400L -> "${sec / 3600L}h ago"
            else -> "${sec / 86_400L}d ago"
        }
    }

    fun wordCountStats(text: String): String {
        val trimmed = text.trim()
        if (trimmed.isEmpty()) return "0 words · <1 min read"
        val words = trimmed.split(Regex("\\s+")).filter { it.isNotEmpty() }.size
        val mins = (words / 220.0).let { m -> if (m < 1.0) "<1" else "${kotlin.math.ceil(m).toInt()}" }
        return "$words words · ${trimmed.length} chars · $mins min read"
    }

    fun chapterLabelFromStageNote(userText: String): String? {
        if (!userText.startsWith("[Stage:")) return null
        val inner = userText.removePrefix("[Stage:").removeSuffix("]").trim()
        val low = inner.lowercase()
        return if (low.contains("move") || low.contains("room") || low.contains("scene") ||
            low.contains("later") || low.contains("outside") || low.contains("morning") || low.contains("night")
        ) {
            "\u2500\u2500  ${inner.take(44)}  \u2500\u2500"
        } else null
    }

    data class SpeakerSegment(
        val speakerIndex: Int,
        val speakerName: String,
        val text: String
    )

    private fun buildSpeakerAliases(names: List<String>): List<Pair<Int, List<String>>> {
        val trimmed = names.map { it.trim() }
        val firstCounts = HashMap<String, Int>()
        for (nm in trimmed) {
            if (nm.isEmpty()) continue
            val fw = nm.split(Regex("\\s+")).firstOrNull().orEmpty().lowercase()
            if (fw.length >= 2) firstCounts[fw] = (firstCounts[fw] ?: 0) + 1
        }
        val out = ArrayList<Pair<Int, List<String>>>()
        for (i in trimmed.indices) {
            val nm = trimmed[i]
            if (nm.isEmpty()) continue
            val aliases = ArrayList<String>()
            aliases.add(nm)
            val fw = nm.split(Regex("\\s+")).firstOrNull().orEmpty()
            if (fw.length >= 2 && !fw.equals(nm, ignoreCase = true) && (firstCounts[fw.lowercase()] ?: 0) == 1) {
                aliases.add(fw)
            }
            out.add((i + 1) to aliases)
        }
        return out
    }

    private fun preprocessSpeakerBreaks(raw: String, aliases: List<Pair<Int, List<String>>>): String {
        val allAls = aliases.flatMap { it.second }.distinct().sortedByDescending { it.length }
        if (allAls.isEmpty()) return raw
        val alPat = allAls.joinToString("|") { Regex.escape(it) }
        var out = Regex(
            "([^\\n])[ \\t]+(?=(?:\\*{0,2})?[(\\[](?:\\s*)(?:$alPat)(?:\\s*)[)\\]]\\s*[:\\u2014\\u2013-]?)",
            RegexOption.IGNORE_CASE
        ).replace(raw, "$1\n\n")
        out = Regex(
            "([.!?\\u2026\"'*\\)\\]])[ \\t]+(?=(?:#{1,4}\\s*)?(?:\\*{0,2})(?:$alPat)(?:\\*{0,2})?\\s*[:\\u2014\\u2013])",
            RegexOption.IGNORE_CASE
        ).replace(out, "$1\n\n")
        return out
    }

    private fun matchSpeakerLine(
        line: String,
        aliases: List<Pair<Int, List<String>>>,
        canonicalNames: List<String>
    ): Triple<Int, String, Boolean>? {
        val t = line.trimStart()
        if (t.isEmpty()) return null
        val prefix = "^(?:[>\\-*\\u2022]\\s+)?(?:#{1,4}\\s*)?(?:\\*{1,2})?"
        for ((idx, alList) in aliases) {
            val canon = canonicalNames.getOrNull(idx - 1)?.trim().orEmpty()
            for (al in alList) {
                val esc = Regex.escape(al)
                val outName = canon.ifEmpty { al }
                // Match: (Name) ..., [Name] ...
                val bracketedRx = Regex(
                    "$prefix([(\\[])\\s*$esc\\s*[)\\]](?:\\*{1,2})?\\s*[:\\u2014\\u2013-]?\\s*\\*?\\s*(.*)$",
                    RegexOption.IGNORE_CASE
                )
                val bm = bracketedRx.find(t)
                if (bm != null) {
                    val rest = bm.groupValues[2].trim()
                    return Triple(idx, if (rest.isNotEmpty()) "$outName: $rest" else "$outName:", rest.isEmpty())
                }
                // Match: **Name:** ..., *Name:* ..., Name: ..., Name — ..., Name - ...
                val plainRx = Regex(
                    "$prefix\\s*$esc\\s*(?:\\*{1,2})?\\s*([:\\u2014\\u2013]|\\s+-)\\s*\\*?\\s*(.*)$",
                    RegexOption.IGNORE_CASE
                )
                val pm = plainRx.find(t)
                if (pm != null) {
                    val rest = pm.groupValues[2].trim()
                    return Triple(idx, if (rest.isNotEmpty()) "$outName: $rest" else "$outName:", rest.isEmpty())
                }
                // Match header-only line: **Name**, ### Name, *Name*, Name
                val headerRx = Regex(
                    "$prefix\\s*$esc\\s*(?:\\*{1,2})?\\s*$",
                    RegexOption.IGNORE_CASE
                )
                if (headerRx.containsMatchIn(t)) {
                    return Triple(idx, "$outName:", true)
                }
            }
        }
        return null
    }

    private fun isStandaloneStageBeat(line: String): Boolean {
        val t = line.trim()
        if (t.length < 18) return false
        return (t.startsWith("(") && t.endsWith(")") && !t.drop(1).dropLast(1).contains("(")) ||
            (t.startsWith("*") && t.endsWith("*") && !t.drop(1).dropLast(1).contains("*"))
    }

    fun splitSpeakerSegments(raw: String, names: List<String>): List<SpeakerSegment> {
        val trimmed = raw.trim()
        if (trimmed.isEmpty()) return emptyList()
        if (names.count { it.trim().isNotEmpty() } < 2) {
            return listOf(SpeakerSegment(0, "", trimmed))
        }
        val aliases = buildSpeakerAliases(names)
        val normalized = preprocessSpeakerBreaks(trimmed, aliases)
        val segs = ArrayList<SpeakerSegment>()
        var curIdx = 0
        var curName = ""
        val buf = StringBuilder()
        var sawBlank = false
        var awaitingHeaderBody = false

        fun flush() {
            val txt = buf.toString().trim()
            buf.clear()
            awaitingHeaderBody = false
            if (txt.isEmpty()) return
            segs.add(SpeakerSegment(curIdx, curName, txt))
        }

        for (rawLine in normalized.lines()) {
            if (rawLine.trim().isEmpty()) {
                sawBlank = true
                if (buf.isNotEmpty() && !awaitingHeaderBody) buf.append('\n')
                continue
            }
            val hit = matchSpeakerLine(rawLine, aliases, names)
            if (hit != null) {
                val (idx, cleanLine, headerEmpty) = hit
                if (buf.isNotEmpty()) flush()
                curIdx = idx
                curName = names.getOrNull(idx - 1)?.trim().orEmpty()
                buf.append(cleanLine)
                sawBlank = false
                awaitingHeaderBody = headerEmpty
            } else if (sawBlank && curIdx > 0 && !awaitingHeaderBody && isStandaloneStageBeat(rawLine)) {
                flush()
                curIdx = 0
                curName = ""
                buf.append(rawLine.trim())
                flush()
                sawBlank = false
            } else {
                if (awaitingHeaderBody) {
                    buf.append(' ').append(rawLine.trim())
                    awaitingHeaderBody = false
                } else {
                    if (buf.isNotEmpty()) buf.append('\n')
                    buf.append(rawLine)
                }
                sawBlank = false
            }
        }
        flush()
        return if (segs.isEmpty()) listOf(SpeakerSegment(0, "", trimmed)) else segs
    }

    fun detectPrimarySpeakerIndex(raw: String, names: List<String>): Int {
        if (raw.isEmpty()) return 0
        val segs = splitSpeakerSegments(raw, names).filter { it.speakerIndex > 0 }
        val distinct = segs.map { it.speakerIndex }.distinct()
        if (distinct.size == 1) return distinct.first()
        val counts = IntArray(names.size)
        for (i in names.indices) {
            val nm = names[i].trim()
            if (nm.isEmpty()) continue
            val esc = Regex.escape(nm)
            val rx = Regex("(?im)^\\s*(?:#{1,4}\\s*)?(?:\\*{1,2})?(?:[(\\[])?\\s*$esc\\s*(?:[)\\]])?(?:\\*{1,2})?\\s*[:\\u2014\\u2013-]")
            counts[i] = rx.findAll(raw).count()
        }
        val activeSpeakers = counts.count { it > 0 }
        if (activeSpeakers != 1) return 0
        for (i in counts.indices) if (counts[i] > 0) return i + 1
        return 0
    }

    fun validatePersonaHealth(p: JSONObject): List<String> {
        val warnings = ArrayList<String>()
        if (p.optString("name", "").trim().isEmpty()) {
            warnings.add("Missing character name.")
        }
        val nar = p.optInt("narration", 0)
        val cad = p.optString("cadence", "").trim().lowercase()
        if (nar == 2 && cad == "casual") {
            warnings.add("Story mode + casual texting cadence may clash.")
        }
        val pace = p.optInt("pace", 50)
        val rlen = p.optString("reply_length", "").trim().lowercase()
        if (pace >= 75 && rlen == "long") {
            warnings.add("High pace (75+) with Long replies can soften snappy pacing.")
        }
        return warnings
    }

    fun formatStorySpan(
        rawInput: String,
        actionColor: Int,
        dialogueColor: Int,
        speakers: List<Pair<String, Int>>,
        smartTypography: Boolean = true,
        searchQuery: String = "",
        extraBannedCsv: String = ""
    ): CharSequence {
        val raw = normalizeTypography(rawInput, smartTypography, extraBannedCsv)
        val sb = SpannableStringBuilder()
        var i = 0
        while (i < raw.length) {
            if (raw[i] == '*') {
                val close = raw.indexOf('*', i + 1)
                if (close > i + 1 && close - i < 280 && raw.indexOf('\n', i + 1).let { nl -> nl < 0 || nl > close }) {
                    val start = sb.length
                    sb.append(raw.substring(i + 1, close))
                    val end = sb.length
                    sb.setSpan(StyleSpan(Typeface.ITALIC), start, end, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                    sb.setSpan(ForegroundColorSpan(actionColor), start, end, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                    i = close + 1
                    continue
                }
            }
            sb.append(raw[i])
            i++
        }
        val built = sb.toString()

        // Brighten quoted dialogue (#12)
        val quoteRx = Regex("([\"\u201c][^\"\u201c\u201d\n]{1,360}[\"\u201d])")
        quoteRx.findAll(built).forEach { m ->
            sb.setSpan(ForegroundColorSpan(dialogueColor), m.range.first, m.range.last + 1, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
        }

        // Speaker name tags & side-whisper highlights (#61, #63)
        for ((speaker, col) in speakers) {
            val nm = speaker.trim()
            if (nm.isEmpty()) continue
            val escNm = Regex.escape(nm)
            val rx = Regex("(?im)^(?:\\($escNm\\)|\\[$escNm\\]|$escNm\\s*[:\\u2014-])")
            rx.findAll(built).forEach { m ->
                sb.setSpan(StyleSpan(Typeface.BOLD), m.range.first, m.range.last + 1, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                sb.setSpan(ForegroundColorSpan(col), m.range.first, m.range.last + 1, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            }
        }
        val whisperRx = Regex("(?im)^(@[A-Za-z][A-Za-z0-9 _-]{0,30}\\s*\\(quietly\\)\\s*[:,-]?)")
        whisperRx.findAll(built).forEach { m ->
            sb.setSpan(StyleSpan(Typeface.BOLD_ITALIC), m.range.first, m.range.last + 1, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            sb.setSpan(ForegroundColorSpan(actionColor), m.range.first, m.range.last + 1, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
        }

        // Inline Find highlight (#17)
        val q = searchQuery.trim()
        if (q.isNotEmpty()) {
            val hitCol = Color.argb(140, 255, 194, 75)
            Regex(Regex.escape(q), RegexOption.IGNORE_CASE).findAll(built).forEach { m ->
                sb.setSpan(BackgroundColorSpan(hitCol), m.range.first, m.range.last + 1, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            }
        }
        return sb
    }

    fun formatMarkdownExport(title: String, personaName: String, turns: JSONArray): String {
        val sb = StringBuilder()
        sb.append("# ").append(title).append("\n\n")
        for (i in 0 until turns.length()) {
            val ob = turns.optJSONObject(i) ?: continue
            val u = ob.optString("user").trim()
            val r = ob.optString("reply").trim()
            if (u.startsWith("[Stage:")) {
                sb.append("\n---\n*").append(u.removePrefix("[Stage:").removeSuffix("]").trim()).append("*\n---\n\n")
            } else if (u.isNotEmpty()) {
                sb.append("**You:** ").append(u).append("\n\n")
            }
            if (r.isNotEmpty()) {
                sb.append("**").append(personaName).append(":** ").append(r).append("\n\n")
            }
        }
        return sb.toString().trim() + "\n"
    }

    private fun escHtml(s: String): String =
        s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    fun buildMinimalEpub(title: String, personaName: String, turns: JSONArray): ByteArray {
        val bodyHtml = StringBuilder()
        bodyHtml.append("<h1>").append(escHtml(title)).append("</h1>")
        for (i in 0 until turns.length()) {
            val ob = turns.optJSONObject(i) ?: continue
            val u = ob.optString("user").trim()
            val r = ob.optString("reply").trim()
            if (u.startsWith("[Stage:")) {
                bodyHtml.append("<hr/><p><em>").append(escHtml(u)).append("</em></p>")
            } else if (u.isNotEmpty()) {
                bodyHtml.append("<p><strong>You:</strong> ").append(escHtml(u)).append("</p>")
            }
            if (r.isNotEmpty()) {
                bodyHtml.append("<p><strong>").append(escHtml(personaName)).append(":</strong> ")
                    .append(escHtml(r).replace("\n", "<br/>")).append("</p>")
            }
        }
        val xhtml = """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><head><title>${escHtml(title)}</title></head><body>$bodyHtml</body></html>"""
        val containerXml = """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>"""
        val opf = """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="bookid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>${escHtml(title)}</dc:title><dc:language>en</dc:language><dc:identifier id="bookid">gremlin-private-${System.currentTimeMillis()}</dc:identifier></metadata>
  <manifest><item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/><item id="ch1" href="story.xhtml" media-type="application/xhtml+xml"/></manifest>
  <spine toc="ncx"><itemref idref="ch1"/></spine>
</package>"""
        val ncx = """<?xml version="1.0" encoding="utf-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><head/><docTitle><text>${escHtml(title)}</text></docTitle><navMap><navPoint id="np1" playOrder="1"><navLabel><text>${escHtml(title)}</text></navLabel><content src="story.xhtml"/></navPoint></navMap></ncx>"""

        val baos = ByteArrayOutputStream()
        ZipOutputStream(baos).use { zos ->
            // mimetype MUST be first & uncompressed (STORED) per EPUB spec
            val mimeBytes = "application/epub+zip".toByteArray(StandardCharsets.US_ASCII)
            val mimeEntry = ZipEntry("mimetype").apply {
                method = ZipEntry.STORED
                size = mimeBytes.size.toLong()
                compressedSize = mimeBytes.size.toLong()
                crc = CRC32().apply { update(mimeBytes) }.value
            }
            zos.putNextEntry(mimeEntry)
            zos.write(mimeBytes)
            zos.closeEntry()

            for ((path, content) in listOf(
                "META-INF/container.xml" to containerXml,
                "OEBPS/content.opf" to opf,
                "OEBPS/toc.ncx" to ncx,
                "OEBPS/story.xhtml" to xhtml
            )) {
                zos.putNextEntry(ZipEntry(path))
                zos.write(content.toByteArray(StandardCharsets.UTF_8))
                zos.closeEntry()
            }
        }
        return baos.toByteArray()
    }

    /** Extract trailing `[Option A: ... | Option B: ...]` footer (#122). */
    fun extractTwoPaths(raw: String): Pair<String, Pair<String, String>?> {
        val m = Regex("(?is)\\[Option\\s*A\\s*:\\s*([^|\\]]+)\\|\\s*Option\\s*B\\s*:\\s*([^\\]]+)\\]\\s*$").find(raw)
            ?: return raw to null
        val body = raw.substring(0, m.range.first).trim()
        val a = m.groupValues[1].trim()
        val b = m.groupValues[2].trim()
        if (a.isEmpty() || b.isEmpty()) return raw to null
        return body to (a to b)
    }

    /** Rotating realistic decoy notes (#172). */
    fun decoyNotesPool(): List<String> = listOf(
        "Groceries & Errands:\n- Almond milk\n- Ground espresso\n- Pick up dry cleaning by 5pm\n- Renew car tag next week",
        "Home Reno Todo:\n- Measure hallway shelf (36 in)\n- Matte black cabinet pulls x8\n- Patch drywall near closet\n- Check thermostat schedule",
        "Weekend Grill Prep:\n- Oak charcoal bag\n- Rosemary, garlic, lemons\n- Foil pans\n- Marinate chicken thighs Friday night",
        "Work Follow-Ups:\n- Send invoice #408\n- Confirm Tuesday call @ 10:30\n- Archive old project receipts\n- Backup workstation drive"
    )

    private val AUTO_PALETTE = intArrayOf(
        0xFFE878B4.toInt(), // Rose Pink
        0xFF63C7F2.toInt(), // Sky Cyan
        0xFFB98EFF.toInt(), // Violet
        0xFFF2A463.toInt(), // Warm Amber
        0xFF5BD39E.toInt(), // Mint Emerald
        0xFFF26D85.toInt(), // Coral Red
        0xFFE8C95D.toInt(), // Soft Gold
        0xFF8AA8FF.toInt(), // Periwinkle
        0xFF4FD1C5.toInt(), // Teal
        0xFFD984E8.toInt()  // Orchid
    )

    private fun colorDistanceSq(a: Int, b: Int): Int {
        val dr = ((a ushr 16) and 0xFF) - ((b ushr 16) and 0xFF)
        val dg = ((a ushr 8) and 0xFF) - ((b ushr 8) and 0xFF)
        val db = (a and 0xFF) - (b and 0xFF)
        return dr * dr + dg * dg + db * db
    }

    /** Deterministically pick a vivid, distinct bubble accent color from a girl's name. */
    fun autoColorForName(name: String, slotIdx: Int = 1, avoidColors: List<Int> = emptyList()): Int {
        val norm = name.trim().lowercase()
        var h = 0
        for (ch in norm) {
            h = h * 31 + ch.code
        }
        val baseIdx = if (norm.isEmpty()) {
            ((slotIdx - 1).coerceAtLeast(0)) % AUTO_PALETTE.size
        } else {
            ((h and 0x7FFFFFFF) + (slotIdx - 1).coerceAtLeast(0)) % AUTO_PALETTE.size
        }
        for (step in 0 until AUTO_PALETTE.size) {
            val cand = AUTO_PALETTE[(baseIdx + step * 3) % AUTO_PALETTE.size]
            if (avoidColors.none { colorDistanceSq(cand, it) < 9000 }) {
                return cand
            }
        }
        return AUTO_PALETTE[baseIdx]
    }

    /** Strip a redundant leading `"Name:"` prefix when the bubble already renders Name as header. */
    fun stripLeadingSpeakerTag(text: String, speakerName: String): String {
        val nm = speakerName.trim()
        if (nm.isEmpty() || text.isEmpty()) return text
        val esc = Regex.escape(nm)
        val rx = Regex(
            "^(?:\\*{1,2})?(?:[(\\[])?\\s*$esc\\s*(?:[)\\]])?(?:\\*{1,2})?\\s*[:\\u2014\\u2013-]+(?:\\*{1,2})?\\s*",
            RegexOption.IGNORE_CASE
        )
        return rx.replaceFirst(text.trimStart(), "").trimStart()
    }

    /** Color-code multi-girl speaker accent (#158). */
    fun speakerAccentColor(speakerIdx: Int, defaultCol: Int): Int = when (speakerIdx) {
        1 -> Color.parseColor("#E67EB6")
        2 -> Color.parseColor("#7BC4E8")
        3 -> Color.parseColor("#B58CEB")
        else -> defaultCol
    }

    fun isChapterMilestoneTurn(turnCount: Int): Boolean = turnCount > 0 && turnCount % 8 == 0
}
