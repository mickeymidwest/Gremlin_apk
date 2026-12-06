package com.gremlin.app.local

import android.app.Activity
import android.app.AlertDialog
import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import com.gremlin.app.R
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URI
import java.net.URL
import java.util.LinkedHashSet

/**
 * Public-URL persona bio + photo importer for Private Mode.
 * Extracts bio text and candidate photo URLs from free public pages or direct
 * image links, shows selectable thumbnails, and downloads chosen photos into
 * app-internal `filesDir/persona_pics/` storage (with `.nomedia`).
 * Never bypasses logins, paywalls, or anti-bot/CAPTCHA challenges.
 */
object PrivateUrlImporter {

    private const val MAX_URLS = 8
    private const val MAX_IMAGES = 24
    private const val MAX_PAGE_BYTES = 1_500_000
    private const val MAX_IMG_BYTES = 15 * 1024 * 1024
    private const val MAX_VIDEO_BYTES = 50 * 1024 * 1024
    private const val CONNECT_MS = 10_000
    private const val READ_MS = 15_000

    data class ExtractedPage(
        val url: String,
        val title: String,
        val bioText: String,
        val imageUrls: List<String>,
        val gatedReason: String = "",
        val storyText: String = "",
        val tags: List<String> = emptyList()
    )

    data class MergedImport(
        val draft: PrivatePersonaParser.ParsedPersonaDraft,
        val rawCombinedText: String,
        val imageUrls: List<String>,
        val warnings: List<String>
    )

    private val DIRECT_IMG_EXT_RX = Regex("(?i)\\.(?:jpe?g|png|webp|gif|bmp)(?:[?#].*)?$")
    private val DIRECT_VID_EXT_RX = Regex("(?i)\\.(?:mp4|webm|mov|m4v)(?:[?#].*)?$")
    private val NOISE_IMG_RX = Regex("(?i)(?:favicon|sprite|\\.svg(?:[?#]|$)|emoji|badge|logo[_-]?small|1x1|tracking|pixel|doubleclick|googlesyndication|adservice|blank\\.gif|spacer)")
    private val IMG_TAG_RX = Regex("(?is)<img\\b[^>]*>")
    private val VIDEO_SRC_TAG_RX = Regex("(?is)<(?:video|source)\\b[^>]*>")
    private val META_TAG_RX = Regex("(?is)<meta\\b[^>]*>")
    private val ANCHOR_IMG_RX = Regex("(?is)<a\\b[^>]*href\\s*=\\s*[\"']([^\"']+\\.(?:jpe?g|png|webp|gif|mp4|webm|mov)(?:[?#][^\"']*)?)[\"'][^>]*>")
    private val ATTR_RX = Regex("(?is)([a-z0-9:_-]+)\\s*=\\s*(?:\"([^\"]*)\"|'([^']*)'|([^\\s>]+))")

    fun parseUrlList(rawInput: String): List<String> {
        val seen = LinkedHashSet<String>()
        for (token in rawInput.split(Regex("[\\s,]+"))) {
            var u = token.trim().trimEnd(')', ']', '>', '"', '\'', '.')
            if (u.isEmpty()) continue
            if (!u.startsWith("http://", ignoreCase = true) && !u.startsWith("https://", ignoreCase = true)) {
                if (u.contains('.') && !u.contains(' ')) u = "https://$u" else continue
            }
            val parsed = try { URI(u) } catch (_: Exception) { null } ?: continue
            val scheme = parsed.scheme?.lowercase().orEmpty()
            if ((scheme == "http" || scheme == "https") && !parsed.host.isNullOrBlank()) {
                seen.add(u)
                if (seen.size >= MAX_URLS) break
            }
        }
        return seen.toList()
    }

    fun isDirectImageUrl(url: String, contentType: String = ""): Boolean {
        val ct = contentType.lowercase()
        if (ct.startsWith("image/") && !ct.contains("svg")) return true
        return DIRECT_IMG_EXT_RX.containsMatchIn(url.trim())
    }

    fun isDirectVideoUrl(url: String, contentType: String = ""): Boolean {
        val ct = contentType.lowercase()
        if (ct.startsWith("video/")) return true
        return DIRECT_VID_EXT_RX.containsMatchIn(url.trim())
    }

    fun isDirectMediaUrl(url: String, contentType: String = ""): Boolean =
        isDirectImageUrl(url, contentType) || isDirectVideoUrl(url, contentType)

    private fun hostOf(url: String): String? = try { URI(url).host?.lowercase() } catch (_: Exception) { null }

    fun isBabepediaUrl(url: String): Boolean = hostOf(url)?.let { it == "babepedia.com" || it.endsWith(".babepedia.com") } == true

    fun isNiftyUrl(url: String): Boolean = hostOf(url)?.let { it == "nifty.org" || it.endsWith(".nifty.org") } == true

    fun isBotGatePage(statusCode: Int, html: String): Boolean {
        if (statusCode == 401 || statusCode == 403 || statusCode == 429) return true
        val low = html.take(32_000).lowercase()
        val hasChallenge = low.contains("cf-turnstile") ||
            low.contains("g-recaptcha") ||
            low.contains("hcaptcha") ||
            low.contains("verify you are human") ||
            low.contains("checking your browser") ||
            (low.contains("just a moment") && low.contains("cloudflare"))
        return hasChallenge
    }

    private fun decodeEntities(s: String): String = s
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", "\"")
        .replace("&#39;", "'")
        .replace("&apos;", "'")
        .replace("&nbsp;", " ")
        .replace(Regex("&#(\\d{2,5});")) { m ->
            m.groupValues[1].toIntOrNull()?.takeIf { it in 32..65535 }?.toChar()?.toString() ?: " "
        }

    private fun parseAttrs(tag: String): Map<String, String> {
        val out = LinkedHashMap<String, String>()
        for (m in ATTR_RX.findAll(tag)) {
            val k = m.groupValues[1].lowercase()
            val v = m.groupValues[2].ifEmpty { m.groupValues[3] }.ifEmpty { m.groupValues[4] }
            if (k.isNotEmpty() && v.isNotEmpty()) out[k] = decodeEntities(v.trim())
        }
        return out
    }

    private fun resolveUrl(baseUrl: String, candidate: String): String? {
        val c = candidate.trim()
        if (c.isEmpty() || c.startsWith("data:", ignoreCase = true) || c.startsWith("javascript:", ignoreCase = true)) return null
        return try {
            val res = URI(baseUrl).resolve(c).toString()
            val low = res.lowercase()
            if ((low.startsWith("http://") || low.startsWith("https://")) && !NOISE_IMG_RX.containsMatchIn(res)) res else null
        } catch (_: Exception) {
            null
        }
    }

    private fun bestSrcFromSrcset(srcset: String): String {
        var bestUrl = ""
        var bestW = -1
        for (entry in srcset.split(',')) {
            val parts = entry.trim().split(Regex("\\s+"))
            val url = parts.firstOrNull().orEmpty()
            if (url.isEmpty()) continue
            val desc = parts.getOrNull(1).orEmpty().lowercase()
            val score = desc.removeSuffix("w").removeSuffix("x").toFloatOrNull()?.toInt() ?: 0
            if (bestUrl.isEmpty() || score >= bestW) {
                bestUrl = url
                bestW = score
            }
        }
        return bestUrl
    }

    private fun stripTags(raw: String): String = decodeEntities(
        raw.replace(Regex("(?is)<(?:script|style)\\b[^>]*>.*?</(?:script|style)>"), " ")
            .replace(Regex("(?is)<br\\s*/?>"), "\n")
            .replace(Regex("(?is)</(?:p|div|li|h[1-6]|tr|blockquote)>"), "\n")
            .replace(Regex("<[^>]+>"), " ")
    ).replace(Regex("[ \t\\x0B\\f\\r]+"), " ")
        .replace(Regex("\\n{3,}"), "\n\n")
        .trim()

    private fun babepediaInfoItems(body: String): Map<String, String> {
        val out = LinkedHashMap<String, String>()
        for (m in Regex("(?is)class=\"info-item\"[^>]*>(.*?)</div>").findAll(body)) {
            val block = m.groupValues[1]
            val label = Regex("(?is)class=\"label\"[^>]*>(.*?)</span>").find(block)
                ?.let { stripTags(it.groupValues[1]) }.orEmpty().trimEnd(':').trim().lowercase()
            val value = Regex("(?is)class=\"value\"[^>]*>(.*?)</span>").find(block)
                ?.let { stripTags(it.groupValues[1]) }.orEmpty().trim()
            if (label.isNotEmpty() && value.isNotEmpty()) out[label] = value
        }
        return out
    }

    private fun extractBabepedia(pageUrl: String, body: String): ExtractedPage {
        val name = Regex("(?is)id=\"babename\"[^>]*>(.*?)<").find(body)
            ?.let { stripTags(it.groupValues[1]) }.orEmpty()
        val bio = Regex("(?is)id=\"biotext\"[^>]*>(.*?)</p>").find(body)
            ?.let { stripTags(it.groupValues[1]) }.orEmpty()
        val items = babepediaInfoItems(body)
        val age = (items["age"] ?: "").filter { it.isDigit() }
        val nat = (items["nationality"] ?: "").trim('(', ')', ' ')
        val country = (items["birthplace"] ?: "").substringAfterLast(',')
            .replace(Regex("\\(#[0-9]+\\)"), "").trim()
            .ifEmpty { nat }
        val lines = ArrayList<String>()
        if (name.isNotEmpty()) lines.add("Name: $name")
        if (age.isNotEmpty()) lines.add("Age: $age")
        if (country.isNotEmpty()) lines.add("Country: $country")
        for ((key, label) in listOf("hair color" to "Hair", "eye color" to "Eyes", "height" to "Height")) {
            val v = items[key].orEmpty()
            if (v.isNotEmpty() && !v.equals("none", ignoreCase = true)) lines.add("$label: $v")
        }
        val build = listOfNotNull(items["body type"], items["measurements"], items["bra/cup size"])
            .filter { it.isNotBlank() && !it.equals("none", ignoreCase = true) }
        if (build.isNotEmpty()) lines.add("Build: " + build.joinToString(", "))
        val marks = listOfNotNull(items["tattoos"], items["piercings"])
            .filter { it.isNotBlank() && !it.equals("none", ignoreCase = true) }
        if (marks.isNotEmpty()) lines.add("Marks: " + marks.joinToString("; "))
        items["ethnicity"]?.takeIf { it.isNotBlank() }?.let { lines.add("Ethnicity: $it") }
        items["professions"]?.takeIf { it.isNotBlank() }?.let { lines.add("Professions: $it") }
        if (bio.isNotEmpty()) lines.add("Extras:\n" + bio.take(2500))
        if (name.isNotEmpty()) {
            val who = buildString {
                if (age.isNotEmpty()) append("a ").append(age).append("-year-old ")
                if (nat.isNotEmpty()) append(nat).append(' ')
                append("woman")
            }
            lines.add("Scenario: $name is $who you have just met; the two of you are alone and the night is still young.")
        }
        val images = LinkedHashSet<String>()
        for (m in Regex("(?is)class=\"thumbnail thumb[0-9][^>]*?src=\"([^\"]+)\"").findAll(body)) {
            val full = m.groupValues[1].replace(Regex("_thumb[0-9]*(?=\\.)"), "")
            resolveUrl(pageUrl, full)?.let(images::add)
        }
        for (m in Regex("(?is)data-src=\"([^\"]*galleries-thumbs[^\"]+)\"").findAll(body)) {
            if (images.size >= MAX_IMAGES) break
            resolveUrl(pageUrl, m.groupValues[1])?.let(images::add)
        }
        return ExtractedPage(pageUrl, name, lines.joinToString("\n").trim(), images.take(MAX_IMAGES).toList())
    }

    private fun extractNifty(pageUrl: String, body: String): ExtractedPage {
        var text = body.replace("\r\n", "\n").replace('\r', '\n')
        val subject = Regex("(?im)^Subject:\\s*(.+)$").find(text)?.groupValues?.get(1)?.trim().orEmpty()
        val title = subject.substringBefore(" (").trim()
        val tags = Regex("\\(([^)]*)\\)").find(subject)?.groupValues?.get(1).orEmpty()
        val author = Regex("(?im)^By\\s+(.+)$").find(text)?.groupValues?.get(1)?.trim().orEmpty()
        val byEnd = Regex("(?im)^By\\s+.*$").find(text)?.range?.last ?: -1
        val donateLine = text.indexOf("donate.nifty.org").let { if (it >= 0) text.indexOf('\n', it) else -1 }
        val cut = maxOf(byEnd, donateLine)
        if (cut in 0 until text.length - 40) text = text.substring(cut + 1)
        text = text.trim().lines().dropWhile { it.isBlank() }.joinToString("\n").trim()
        val head = ArrayList<String>()
        if (title.isNotEmpty()) head.add("Title: $title")
        if (author.isNotEmpty()) head.add("Author: $author")
        if (tags.isNotEmpty()) head.add("Tags: $tags")
        val full = (head.joinToString("\n") + "\n\n" + text).trim()
        val tagList = tags.split(',').map { it.trim() }.filter { it.isNotEmpty() }.take(6)
        return ExtractedPage(
            url = pageUrl,
            title = title,
            bioText = if (full.isEmpty()) "" else "Scenario: " + full.take(1900),
            imageUrls = emptyList(),
            storyText = full,
            tags = tagList
        )
    }

    fun extractBioAndImages(pageUrl: String, body: String, contentType: String = ""): ExtractedPage {
        if (isBabepediaUrl(pageUrl)) return extractBabepedia(pageUrl, body)
        if (isNiftyUrl(pageUrl)) return extractNifty(pageUrl, body)
        val trimBody = body.trim()
        val ctLow = contentType.lowercase()
        val looksHtml = ctLow.contains("html") || trimBody.startsWith("<!", ignoreCase = true) ||
            trimBody.contains("<html", ignoreCase = true) || trimBody.contains("<body", ignoreCase = true)

        if (!looksHtml) {
            val inlineImgRx = Regex("(?i)https?://[^\\s\"'<>]+\\.(?:jpe?g|png|webp|gif|mp4|webm|mov)(?:\\?[^\\s\"'<>]*)?")
            val imgs = inlineImgRx.findAll(trimBody).mapNotNull { resolveUrl(pageUrl, it.value) }.distinct().take(MAX_IMAGES).toList()
            return ExtractedPage(pageUrl, "", trimBody.take(12_000), imgs)
        }

        var title = ""
        var metaDesc = ""
        val images = LinkedHashSet<String>()

        Regex("(?is)<title[^>]*>(.*?)</title>").find(body)?.let {
            title = decodeEntities(it.groupValues[1].replace(Regex("<[^>]+>"), " ").replace(Regex("\\s+"), " ").trim())
        }

        for (mt in META_TAG_RX.findAll(body)) {
            val attrs = parseAttrs(mt.value)
            val key = (attrs["property"] ?: attrs["name"] ?: "").lowercase()
            val content = attrs["content"].orEmpty().trim()
            if (content.isEmpty()) continue
            when (key) {
                "og:title", "twitter:title" -> if (title.isEmpty()) title = content
                "og:description", "twitter:description", "description" -> if (content.length > metaDesc.length) metaDesc = content
                "og:image", "og:image:secure_url", "twitter:image", "twitter:image:src",
                "og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream" -> resolveUrl(pageUrl, content)?.let(images::add)
            }
        }

        for (tagMatch in IMG_TAG_RX.findAll(body)) {
            if (images.size >= MAX_IMAGES) break
            val attrs = parseAttrs(tagMatch.value)
            val w = attrs["width"]?.filter { it.isDigit() }?.toIntOrNull()
            val h = attrs["height"]?.filter { it.isDigit() }?.toIntOrNull()
            if ((w != null && w in 1..48) || (h != null && h in 1..48)) continue
            val srcsetBest = listOfNotNull(attrs["srcset"], attrs["data-srcset"])
                .map(::bestSrcFromSrcset).firstOrNull { it.isNotEmpty() }.orEmpty()
            for (cand in listOfNotNull(attrs["data-src"], attrs["data-original"], attrs["data-lazy-src"], srcsetBest.takeIf { it.isNotEmpty() }, attrs["src"])) {
                resolveUrl(pageUrl, cand)?.let(images::add)
            }
        }
        for (vm in VIDEO_SRC_TAG_RX.findAll(body)) {
            if (images.size >= MAX_IMAGES) break
            val attrs = parseAttrs(vm.value)
            for (cand in listOfNotNull(attrs["src"], attrs["data-src"], attrs["poster"])) {
                resolveUrl(pageUrl, cand)?.let(images::add)
            }
        }
        for (am in ANCHOR_IMG_RX.findAll(body)) {
            if (images.size >= MAX_IMAGES) break
            resolveUrl(pageUrl, am.groupValues[1])?.let(images::add)
        }

        var stripped = body
            .replace(Regex("(?is)<script\\b[^>]*>.*?</script>"), "\n")
            .replace(Regex("(?is)<style\\b[^>]*>.*?</style>"), "\n")
            .replace(Regex("(?is)<noscript\\b[^>]*>.*?</noscript>"), "\n")
            .replace(Regex("(?is)<nav\\b[^>]*>.*?</nav>"), "\n")
            .replace(Regex("(?is)<footer\\b[^>]*>.*?</footer>"), "\n")
            .replace(Regex("(?is)<(?:br|p|div|li|h[1-6]|tr|section|article|blockquote)\\b[^>]*>"), "\n")
            .replace(Regex("<[^>]+>"), " ")
        stripped = decodeEntities(stripped)
            .replace(Regex("[ \\t\\x0B\\f\\r]+"), " ")
            .replace(Regex("\\n{3,}"), "\n\n")
            .trim()

        val cleanTitle = title.substringBefore(" | ").substringBefore(" - ").substringBefore(" — ").trim()
        val bioParts = ArrayList<String>()
        if (cleanTitle.isNotEmpty() && cleanTitle.length <= 60) bioParts.add("Name: $cleanTitle")
        if (metaDesc.isNotEmpty() && !stripped.contains(metaDesc.take(40))) bioParts.add(metaDesc)
        if (stripped.isNotEmpty()) bioParts.add(stripped.take(8_000))

        return ExtractedPage(
            url = pageUrl,
            title = cleanTitle,
            bioText = bioParts.joinToString("\n\n").trim(),
            imageUrls = images.take(MAX_IMAGES).toList()
        )
    }

    fun mergeExtractedPages(pages: List<ExtractedPage>, extraNotes: String = ""): MergedImport {
        val warnings = ArrayList<String>()
        val images = LinkedHashSet<String>()
        val textBlocks = ArrayList<String>()
        for (p in pages) {
            if (p.gatedReason.isNotEmpty()) warnings.add("${p.url}: ${p.gatedReason}")
            p.imageUrls.forEach { if (images.size < MAX_IMAGES) images.add(it) }
            if (p.bioText.isNotEmpty()) textBlocks.add(p.bioText)
        }
        if (extraNotes.trim().isNotEmpty()) textBlocks.add(extraNotes.trim())
        val combined = textBlocks.joinToString("\n\n").trim()
        val draft = PrivatePersonaParser.parseSingleDraft(combined) ?: PrivatePersonaParser.ParsedPersonaDraft()
        val tagBag = pages.flatMap { it.tags }.distinct().take(4)
        if (draft.folder.isBlank() && tagBag.isNotEmpty()) draft.folder = tagBag.joinToString(", ")
        PrivatePersonaParser.reconcileDraft(draft)
        val firstTitle = pages.firstOrNull { it.title.isNotEmpty() }?.title.orEmpty()
        if ((draft.name.isBlank() || draft.name == "Imported") && firstTitle.isNotEmpty()) {
            draft.name = firstTitle.take(48)
        }
        if (draft.scenario.isBlank() && combined.isNotEmpty()) {
            draft.scenario = combined.take(2000)
        }
        return MergedImport(draft, combined, images.toList(), warnings)
    }

    private fun readHttpBytes(urlStr: String, maxBytes: Int): Triple<Int, String, ByteArray?> {
        var cur = urlStr
        for (hop in 0..3) {
            val conn = (URL(cur).openConnection() as HttpURLConnection).apply {
                instanceFollowRedirects = false
                connectTimeout = CONNECT_MS
                readTimeout = READ_MS
                setRequestProperty("User-Agent", "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/124.0 Mobile Safari/537.36")
                setRequestProperty("Accept", "text/html,application/xhtml+xml,application/json,image/*,*/*;q=0.8")
            }
            try {
                val code = conn.responseCode
                if (code in 301..303 || code == 307 || code == 308) {
                    val loc = conn.getHeaderField("Location").orEmpty().trim()
                    if (loc.isEmpty()) return Triple(code, "", null)
                    cur = resolveUrl(cur, loc) ?: return Triple(code, "", null)
                    continue
                }
                val ct = conn.contentType.orEmpty()
                val stream = if (code in 200..299) conn.inputStream else conn.errorStream
                if (stream == null) return Triple(code, ct, ByteArray(0))
                val buf = ByteArray(8192)
                val out = java.io.ByteArrayOutputStream()
                var total = 0
                stream.use { inp ->
                    while (true) {
                        val n = inp.read(buf)
                        if (n <= 0) break
                        val take = minOf(n, maxBytes - total)
                        if (take > 0) {
                            out.write(buf, 0, take)
                            total += take
                        }
                        if (total >= maxBytes) break
                    }
                }
                return Triple(code, ct, out.toByteArray())
            } finally {
                conn.disconnect()
            }
        }
        return Triple(310, "", null)
    }

    private fun fetchOneUrl(url: String): ExtractedPage {
        if (isDirectMediaUrl(url)) {
            return ExtractedPage(url, "", "", listOf(url))
        }
        val (code, ct, bytes) = try {
            readHttpBytes(url, MAX_PAGE_BYTES)
        } catch (e: Exception) {
            return ExtractedPage(url, "", "", emptyList(), "Fetch error: ${e.message ?: "unreachable"}")
        }
        if (bytes == null) return ExtractedPage(url, "", "", emptyList(), "Redirect loop or empty response ($code)")
        if (isDirectMediaUrl(url, ct)) {
            return ExtractedPage(url, "", "", listOf(url))
        }
        val text = bytes.toString(Charsets.UTF_8)
        if (isBotGatePage(code, text)) {
            return ExtractedPage(url, "", "", emptyList(), "Requires login or CAPTCHA/anti-bot check (HTTP $code) — paste bio text directly instead")
        }
        if (code !in 200..299) {
            return ExtractedPage(url, "", "", emptyList(), "HTTP $code")
        }
        return extractBioAndImages(url, text, ct)
    }

    /** Fetch a story page (Nifty etc.) and return it with `storyText` filled. */
    fun fetchStoryFromUrl(url: String): ExtractedPage? {
        val page = fetchOneUrl(url)
        if (page.storyText.isNotBlank()) return page
        // Nifty is handled above; other plain-text pages are taken as-is.
        if (!isBabepediaUrl(url) && page.bioText.trim().length > 200) {
            return page.copy(storyText = page.bioText.trim())
        }
        return null
    }

    fun downloadImageToAppFiles(context: Context, imageUrl: String): String {
        val maxCap = if (isDirectVideoUrl(imageUrl)) MAX_VIDEO_BYTES else MAX_IMG_BYTES
        val (code, ct, bytes) = try {
            readHttpBytes(imageUrl, maxCap)
        } catch (_: Exception) {
            return ""
        }
        if (code !in 200..299 || bytes == null || bytes.size < 256) return ""
        val isVideo = isDirectVideoUrl(imageUrl, ct)
        if (!isVideo) {
            val isGif = ct.lowercase().contains("gif") || imageUrl.substringBefore('?').lowercase().endsWith(".gif")
            if (!isGif) {
                val decoded = try { BitmapFactory.decodeByteArray(bytes, 0, bytes.size) } catch (_: Exception) { null }
                if (decoded == null && !ct.lowercase().startsWith("image/")) return ""
                decoded?.recycle()
            }
        }
        val ext = PrivateMediaHelper.extensionFromMimeAndName(ct, imageUrl)
        val dir = PrivateMediaHelper.ensureNoMedia(context)
        val outFile = File(dir, "url_${System.currentTimeMillis()}_${(0..999).random()}.$ext")
        return try {
            outFile.writeBytes(bytes)
            outFile.absolutePath
        } catch (_: Exception) {
            ""
        }
    }

    private fun decodeThumbnail(bytes: ByteArray, maxPx: Int = 180): Bitmap? {
        val opts = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeByteArray(bytes, 0, bytes.size, opts)
        val maxDim = maxOf(opts.outWidth, opts.outHeight)
        if (maxDim <= 0) return null
        var sample = 1
        while (maxDim / sample > maxPx * 2) sample *= 2
        val decOpts = BitmapFactory.Options().apply { inSampleSize = sample }
        return try { BitmapFactory.decodeByteArray(bytes, 0, bytes.size, decOpts) } catch (_: Exception) { null }
    }

    fun openImportDialog(
        activity: Activity,
        api: PrivateApiClient,
        modeTitle: String = "Import persona & pics from URL(s)",
        picsOnly: Boolean = false,
        onStatus: (String) -> Unit,
        onImported: (persona: JSONObject, downloadedPaths: List<String>) -> Unit
    ) {
        if (api.offlineStealthMode) {
            onStatus("Turn off Offline / Airplane Stealth in Vault to fetch web URLs.")
            return
        }
        val d = activity.resources.displayMetrics.density
        val pad = (16 * d).toInt()
        val box = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, pad / 2, pad, 0)
        }
        val urlsEt = EditText(activity).apply {
            hint = if (picsOnly) "Image, GIF, video, or profile URL(s) (1 per line)"
            else "Babepedia profile, other free bio page, and/or direct image/GIF/video URL(s) (1 per line)"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_MULTI_LINE or InputType.TYPE_TEXT_VARIATION_URI
            minLines = 3
        }
        val notesEt = EditText(activity).apply {
            hint = "Optional: extra pasted bio / character notes"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_MULTI_LINE
            minLines = 2
            visibility = if (picsOnly) View.GONE else View.VISIBLE
        }
        box.addView(TextView(activity).apply {
            text = "Paste a Babepedia profile link (name, age, stats and photos are mapped for you) or any public bio page / direct image links. You'll preview & pick which media to save."
            textSize = 12f
            setPadding(0, 0, 0, (8 * d).toInt())
        })
        box.addView(urlsEt)
        if (!picsOnly) box.addView(notesEt)

        AlertDialog.Builder(activity)
            .setTitle(modeTitle)
            .setView(ScrollView(activity).apply { addView(box) })
            .setPositiveButton("Fetch") { _, _ ->
                val urls = parseUrlList(urlsEt.text.toString())
                val notes = notesEt.text.toString().trim()
                if (urls.isEmpty() && notes.isEmpty()) {
                    onStatus("Paste at least one valid http(s) URL.")
                    return@setPositiveButton
                }
                onStatus("Fetching ${urls.size} URL(s)…")
                Thread {
                    val pages = urls.map(::fetchOneUrl)
                    val merged = mergeExtractedPages(pages, notes)
                    activity.runOnUiThread {
                        if (activity.isFinishing || activity.isDestroyed) return@runOnUiThread
                        showPreviewAndDownloadDialog(activity, merged, picsOnly, onStatus, onImported)
                    }
                }.start()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun showPreviewAndDownloadDialog(
        activity: Activity,
        merged: MergedImport,
        picsOnly: Boolean,
        onStatus: (String) -> Unit,
        onImported: (persona: JSONObject, downloadedPaths: List<String>) -> Unit
    ) {
        val d = activity.resources.displayMetrics.density
        val pad = (14 * d).toInt()
        val box = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, pad / 2, pad, 0)
        }
        if (merged.warnings.isNotEmpty()) {
            box.addView(TextView(activity).apply {
                text = merged.warnings.joinToString("\n")
                textSize = 12f
                setTextColor(0xFFFFC24B.toInt())
                setPadding(0, 0, 0, (8 * d).toInt())
            })
        }
        val basePersona = run {
            val trimRaw = merged.rawCombinedText.trim()
            if (trimRaw.startsWith("{") || trimRaw.startsWith("[")) {
                val arr = try { PrivatePersonaParser.parsePersonasJsonArray(trimRaw) } catch (_: Exception) { JSONArray() }
                if (arr.length() > 0) PrivatePersonaParser.reconcilePersonaJson(arr.getJSONObject(0)).first
                else PrivatePersonaParser.toJson(merged.draft)
            } else {
                PrivatePersonaParser.toJson(merged.draft)
            }
        }
        val nameEt = EditText(activity).apply {
            hint = "Persona name"
            setText(basePersona.optString("name", ""))
        }
        val presetTv = TextView(activity).apply {
            text = "Traits: ${basePersona.optString("preset", "Flirty")}"
            textSize = 12f
        }
        val scenEt = EditText(activity).apply {
            hint = "Extracted bio / scenario"
            setText(basePersona.optString("scenario", ""))
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_MULTI_LINE
            minLines = 3
        }
        if (!picsOnly) {
            box.addView(TextView(activity).apply { text = "Name"; textSize = 12f })
            box.addView(nameEt)
            box.addView(presetTv)
            box.addView(TextView(activity).apply { text = "Extracted bio / scenario"; textSize = 12f; setPadding(0, (6 * d).toInt(), 0, 0) })
            box.addView(scenEt)
        }

        val checks = ArrayList<CheckBox>()
        val imgList = merged.imageUrls
        if (imgList.isNotEmpty()) {
            val headerRow = LinearLayout(activity).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(0, (10 * d).toInt(), 0, (4 * d).toInt())
            }
            headerRow.addView(TextView(activity).apply {
                text = "Found ${imgList.size} image(s) — check ones to download:"
                textSize = 12f
                layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
            })
            val allBtn = Button(activity).apply {
                text = "All"; isAllCaps = false
                setOnClickListener { checks.forEach { it.isChecked = true } }
            }
            val noneBtn = Button(activity).apply {
                text = "None"; isAllCaps = false
                setOnClickListener { checks.forEach { it.isChecked = false } }
            }
            headerRow.addView(allBtn); headerRow.addView(noneBtn)
            box.addView(headerRow)

            val thumbSize = (56 * d).toInt()
            imgList.forEachIndexed { idx, imgUrl ->
                val row = LinearLayout(activity).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = Gravity.CENTER_VERTICAL
                    setPadding(0, (4 * d).toInt(), 0, (4 * d).toInt())
                }
                val thumb = ImageView(activity).apply {
                    layoutParams = LinearLayout.LayoutParams(thumbSize, thumbSize)
                    scaleType = ImageView.ScaleType.CENTER_CROP
                    setBackgroundColor(0x22FFFFFF)
                }
                val shortName = imgUrl.substringAfterLast('/').substringBefore('?').ifEmpty { imgUrl }.take(34)
                val badge = PrivateMediaHelper.mediaBadge(imgUrl)
                val shortLabel = if (badge.isNotEmpty()) "[$badge] $shortName" else shortName
                val cb = CheckBox(activity).apply {
                    text = shortLabel
                    isChecked = idx < 4
                    layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
                }
                checks.add(cb)
                row.addView(thumb); row.addView(cb)
                box.addView(row)
                if (!PrivateMediaHelper.isVideoPath(imgUrl)) {
                    // Async thumbnail preview for photos & GIFs
                    Thread {
                        val (code, _, bytes) = try { readHttpBytes(imgUrl, 1_500_000) } catch (_: Exception) { Triple(0, "", null) }
                        val bmp = if (code in 200..299 && bytes != null) decodeThumbnail(bytes) else null
                        if (bmp != null) {
                            activity.runOnUiThread {
                                if (!activity.isFinishing && !activity.isDestroyed) thumb.setImageBitmap(bmp)
                            }
                        }
                    }.start()
                }
            }
        } else if (picsOnly) {
            box.addView(TextView(activity).apply {
                text = "No downloadable photos, GIFs or clips found on those URL(s)."
                textSize = 13f
            })
        }

        val actionLabel = if (picsOnly) "Download selected (${imgList.size})" else "Download & Import"
        AlertDialog.Builder(activity)
            .setTitle(if (picsOnly) "Pick media to add" else "Review imported persona")
            .setView(ScrollView(activity).apply { addView(box) })
            .setPositiveButton(actionLabel) { _, _ ->
                val finalPersona = JSONObject(basePersona.toString())
                if (!picsOnly) {
                    val nm = nameEt.text.toString().trim()
                    if (nm.isNotEmpty()) finalPersona.put("name", nm)
                    val sc = scenEt.text.toString().trim()
                    if (sc.isNotEmpty()) finalPersona.put("scenario", sc)
                }
                val rawPickedUrls = imgList.filterIndexed { i, _ -> checks.getOrNull(i)?.isChecked == true }
                val pickedUrls = PrivateMediaHelper.filterAppendWithQuotas(emptyList(), rawPickedUrls).added
                if (pickedUrls.isEmpty()) {
                    if (picsOnly) onStatus("No media selected.")
                    else onImported(finalPersona, emptyList())
                    return@setPositiveButton
                }
                onStatus("Downloading ${pickedUrls.size} media item(s)…")
                Thread {
                    val paths = pickedUrls.mapNotNull { u -> downloadImageToAppFiles(activity, u).takeIf { it.isNotEmpty() } }
                    if (paths.isNotEmpty()) {
                        val existing = finalPersona.optJSONArray("pics") ?: JSONArray()
                        paths.forEach(existing::put)
                        finalPersona.put("pics", existing)
                        if (finalPersona.optString("picture").isEmpty()) finalPersona.put("picture", paths.first())
                    }
                    activity.runOnUiThread {
                        if (!activity.isFinishing && !activity.isDestroyed) onImported(finalPersona, paths)
                    }
                }.start()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }
}
