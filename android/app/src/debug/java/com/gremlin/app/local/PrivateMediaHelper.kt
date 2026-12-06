package com.gremlin.app.local

import android.content.Context
import android.graphics.Bitmap
import android.graphics.ImageDecoder
import android.graphics.drawable.AnimatedImageDrawable
import android.media.MediaMetadataRetriever
import android.net.Uri
import android.os.Build
import android.provider.OpenableColumns
import android.widget.ImageView
import java.io.File
import java.util.concurrent.atomic.AtomicInteger

/**
 * Shared helper for Private Mode girl media: photos, animated GIFs, and short videos.
 */
object PrivateMediaHelper {

    enum class MediaKind { PHOTO, GIF, VIDEO }

    data class MediaCounts(val photos: Int, val gifs: Int, val videos: Int) {
        val total: Int get() = photos + gifs + videos
    }

    data class AppendQuotaResult(
        val added: List<String>,
        val skippedPhotos: Int,
        val skippedGifs: Int,
        val skippedVideos: Int
    ) {
        val totalSkipped: Int get() = skippedPhotos + skippedGifs + skippedVideos
    }

    const val MAX_PHOTOS_PER_GIRL = 12
    const val MAX_GIFS_PER_GIRL = 6
    const val MAX_VIDEOS_PER_GIRL = 3
    const val MAX_MEDIA_PER_GIRL = MAX_PHOTOS_PER_GIRL + MAX_GIFS_PER_GIRL + MAX_VIDEOS_PER_GIRL
    const val MAX_MEDIA_BYTES = 100L * 1024L * 1024L

    val VIDEO_EXTENSIONS = setOf("mp4", "webm", "mov", "m4v", "3gp", "mkv")
    val GIF_EXTENSIONS = setOf("gif")
    val PHOTO_EXTENSIONS = setOf("jpg", "jpeg", "png", "webp", "bmp")

    private val seq = AtomicInteger(0)

    fun classifyPath(pathOrUrl: String): MediaKind {
        val clean = pathOrUrl.substringBefore('?').substringBefore('#').trim().lowercase()
        val ext = clean.substringAfterLast('.', "")
        return when {
            ext in GIF_EXTENSIONS -> MediaKind.GIF
            ext in VIDEO_EXTENSIONS -> MediaKind.VIDEO
            else -> MediaKind.PHOTO
        }
    }

    fun isVideoPath(pathOrUrl: String): Boolean = classifyPath(pathOrUrl) == MediaKind.VIDEO

    fun isGifPath(pathOrUrl: String): Boolean = classifyPath(pathOrUrl) == MediaKind.GIF

    fun mediaBadge(pathOrUrl: String): String = when (classifyPath(pathOrUrl)) {
        MediaKind.GIF -> "GIF"
        MediaKind.VIDEO -> "\u25b6 CLIP"
        MediaKind.PHOTO -> ""
    }

    fun formatDurationMs(ms: Long): String {
        if (ms <= 0L) return ""
        val totalSec = (ms / 1000L).coerceAtLeast(1L)
        val mins = totalSec / 60L
        val secs = totalSec % 60L
        return "$mins:${secs.toString().padStart(2, '0')}"
    }

    fun extensionFromMimeAndName(mimeType: String?, fileName: String?): String {
        val mime = mimeType?.trim()?.lowercase().orEmpty()
        when {
            mime == "image/gif" -> return "gif"
            mime == "image/png" -> return "png"
            mime == "image/webp" -> return "webp"
            mime == "image/bmp" -> return "bmp"
            mime == "image/jpeg" || mime == "image/jpg" -> return "jpg"
            mime == "video/mp4" || mime == "video/m4v" -> return "mp4"
            mime == "video/webm" -> return "webm"
            mime == "video/quicktime" -> return "mov"
            mime == "video/3gpp" -> return "3gp"
            mime == "video/x-matroska" -> return "mkv"
        }
        val rawExt = fileName?.substringBefore('?')?.substringBefore('#')
            ?.substringAfterLast('.', "")?.trim()?.lowercase().orEmpty()
        return when {
            rawExt == "jpeg" -> "jpg"
            rawExt == "m4v" -> "mp4"
            rawExt in GIF_EXTENSIONS || rawExt in VIDEO_EXTENSIONS || rawExt in PHOTO_EXTENSIONS -> rawExt
            mime.startsWith("video/") -> "mp4"
            else -> "jpg"
        }
    }

    fun preferredBackdropPath(pics: List<String>, customBackdrop: String): String? {
        if (customBackdrop.isNotEmpty() && !isVideoPath(customBackdrop)) return customBackdrop
        return pics.firstOrNull { it.isNotEmpty() && !isVideoPath(it) }
            ?: pics.firstOrNull { it.isNotEmpty() }
    }

    fun limitForKind(kind: MediaKind): Int = when (kind) {
        MediaKind.PHOTO -> MAX_PHOTOS_PER_GIRL
        MediaKind.GIF -> MAX_GIFS_PER_GIRL
        MediaKind.VIDEO -> MAX_VIDEOS_PER_GIRL
    }

    fun countByKind(paths: List<String>): MediaCounts {
        var photos = 0
        var gifs = 0
        var videos = 0
        for (p in paths) {
            if (p.isBlank()) continue
            when (classifyPath(p)) {
                MediaKind.PHOTO -> photos++
                MediaKind.GIF -> gifs++
                MediaKind.VIDEO -> videos++
            }
        }
        return MediaCounts(photos, gifs, videos)
    }

    fun formatQuotaSummary(paths: List<String>): String {
        val c = countByKind(paths)
        return "Pics ${c.photos}/$MAX_PHOTOS_PER_GIRL  \u00b7  GIFs ${c.gifs}/$MAX_GIFS_PER_GIRL  \u00b7  Vids ${c.videos}/$MAX_VIDEOS_PER_GIRL"
    }

    fun filterAppendWithQuotas(existing: List<String>, candidates: List<String>): AppendQuotaResult {
        val counts = countByKind(existing)
        var photos = counts.photos
        var gifs = counts.gifs
        var videos = counts.videos
        var skipPhotos = 0
        var skipGifs = 0
        var skipVideos = 0
        val added = ArrayList<String>()
        for (p in candidates) {
            if (p.isBlank()) continue
            when (classifyPath(p)) {
                MediaKind.PHOTO -> if (photos < MAX_PHOTOS_PER_GIRL) {
                    photos++; added.add(p)
                } else skipPhotos++
                MediaKind.GIF -> if (gifs < MAX_GIFS_PER_GIRL) {
                    gifs++; added.add(p)
                } else skipGifs++
                MediaKind.VIDEO -> if (videos < MAX_VIDEOS_PER_GIRL) {
                    videos++; added.add(p)
                } else skipVideos++
            }
        }
        return AppendQuotaResult(added, skipPhotos, skipGifs, skipVideos)
    }

    fun quotaSkipMessage(res: AppendQuotaResult): String {
        val parts = ArrayList<String>()
        if (res.skippedPhotos > 0) parts.add("${res.skippedPhotos} pic(s) [max $MAX_PHOTOS_PER_GIRL]")
        if (res.skippedGifs > 0) parts.add("${res.skippedGifs} GIF(s) [max $MAX_GIFS_PER_GIRL]")
        if (res.skippedVideos > 0) parts.add("${res.skippedVideos} vid(s) [max $MAX_VIDEOS_PER_GIRL]")
        return if (parts.isEmpty()) "" else "Skipped ${parts.joinToString(", ")}."
    }

    fun ensureNoMedia(context: Context): File {
        val dir = File(context.filesDir, "persona_pics").apply { mkdirs() }
        try { File(dir, ".nomedia").createNewFile() } catch (_: Exception) {}
        return dir
    }

    fun copyMediaToVault(context: Context, uri: Uri): Pair<String, String> {
        val cr = context.contentResolver
        var displayName: String? = uri.lastPathSegment
        var knownSize = -1L
        try {
            cr.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE), null, null, null)?.use { c ->
                if (c.moveToFirst()) {
                    val nameIdx = c.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                    val sizeIdx = c.getColumnIndex(OpenableColumns.SIZE)
                    if (nameIdx >= 0) displayName = c.getString(nameIdx)
                    if (sizeIdx >= 0 && !c.isNull(sizeIdx)) knownSize = c.getLong(sizeIdx)
                }
            }
        } catch (_: Exception) {}

        if (knownSize > MAX_MEDIA_BYTES) {
            return "" to "Skipped file over 100 MB — pick a shorter clip."
        }

        val ext = extensionFromMimeAndName(cr.getType(uri), displayName)
        val dir = ensureNoMedia(context)
        val prefix = when (classifyPath("file.$ext")) {
            MediaKind.GIF -> "gif"
            MediaKind.VIDEO -> "clip"
            MediaKind.PHOTO -> "pic"
        }
        val outFile = File(dir, "${prefix}_${System.currentTimeMillis()}_${seq.incrementAndGet()}.$ext")
        return try {
            val inp = cr.openInputStream(uri) ?: return "" to "Couldn't open selected media."
            var total = 0L
            val buf = ByteArray(16 * 1024)
            inp.use { src ->
                outFile.outputStream().use { dst ->
                    while (true) {
                        val n = src.read(buf)
                        if (n <= 0) break
                        total += n
                        if (total > MAX_MEDIA_BYTES) {
                            try { outFile.delete() } catch (_: Exception) {}
                            return "" to "Skipped file over 100 MB — pick a shorter clip."
                        }
                        dst.write(buf, 0, n)
                    }
                }
            }
            if (total <= 0L) {
                try { outFile.delete() } catch (_: Exception) {}
                return "" to "Selected file was empty."
            }
            outFile.absolutePath to ""
        } catch (_: Exception) {
            try { outFile.delete() } catch (_: Exception) {}
            "" to "Couldn't import selected media."
        }
    }

    fun extractVideoPosterAndDuration(path: String): Pair<Bitmap?, Long> {
        val mmr = MediaMetadataRetriever()
        return try {
            mmr.setDataSource(path)
            val dur = mmr.extractMetadata(MediaMetadataRetriever.METADATA_KEY_DURATION)?.toLongOrNull() ?: 0L
            val bmp = mmr.getFrameAtTime(0L, MediaMetadataRetriever.OPTION_CLOSEST_SYNC)
                ?: mmr.getFrameAtTime(-1L)
            bmp to dur
        } catch (_: Exception) {
            null to 0L
        } finally {
            try { mmr.release() } catch (_: Exception) {}
        }
    }

    fun stopImageAnimation(imageView: ImageView) {
        if (Build.VERSION.SDK_INT >= 28) {
            val d = imageView.drawable
            if (d is AnimatedImageDrawable) d.stop()
        }
    }

    fun bindImageOrGif(imageView: ImageView, path: String, animate: Boolean = true): Boolean {
        stopImageAnimation(imageView)
        if (path.isEmpty()) {
            imageView.setImageDrawable(null)
            return false
        }
        val f = File(path)
        if (!f.exists()) {
            imageView.setImageDrawable(null)
            return false
        }
        return try {
            when (classifyPath(path)) {
                MediaKind.VIDEO -> {
                    val (bmp, _) = extractVideoPosterAndDuration(path)
                    if (bmp != null) {
                        imageView.setImageBitmap(bmp)
                        true
                    } else {
                        imageView.setImageDrawable(null)
                        false
                    }
                }
                MediaKind.GIF -> {
                    if (Build.VERSION.SDK_INT >= 28) {
                        val drawable = ImageDecoder.decodeDrawable(ImageDecoder.createSource(f))
                        imageView.setImageDrawable(drawable)
                        if (animate && drawable is AnimatedImageDrawable) drawable.start()
                    } else {
                        imageView.setImageURI(Uri.fromFile(f))
                    }
                    true
                }
                MediaKind.PHOTO -> {
                    if (Build.VERSION.SDK_INT >= 28 && path.lowercase().endsWith(".webp")) {
                        val drawable = ImageDecoder.decodeDrawable(ImageDecoder.createSource(f))
                        imageView.setImageDrawable(drawable)
                        if (animate && drawable is AnimatedImageDrawable) drawable.start()
                    } else {
                        imageView.setImageURI(Uri.fromFile(f))
                    }
                    true
                }
            }
        } catch (_: Exception) {
            try {
                imageView.setImageURI(Uri.fromFile(f))
                true
            } catch (_: Exception) {
                imageView.setImageDrawable(null)
                false
            }
        }
    }
}
