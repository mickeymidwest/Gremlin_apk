package com.gremlin.app.local

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Matrix
import android.net.Uri
import androidx.exifinterface.media.ExifInterface
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.InputStream
import kotlin.math.max
import kotlin.math.roundToInt

/**
 * REA Mode image prep for OCR + vision: decode a camera photo / screenshot
 * at a sane size (power-of-two subsampling so a 12 MP photo never decodes at
 * full 48 MB), turn it upright from its EXIF orientation, shrink it only if
 * its longest edge is over [MAX_EDGE_PX], and encode JPEG at [JPEG_QUALITY].
 * Images already at or under [MAX_EDGE_PX] keep their full resolution.
 */
object ReaImageCodec {
    const val MAX_EDGE_PX = 1600
    const val JPEG_QUALITY = 88
    const val CAMERA_CACHE_DIR = "rea_camera"   // must match res/xml/file_paths.xml
    private const val STALE_MS = 60L * 60L * 1000L

    /** Largest power-of-two inSampleSize that keeps the longest edge >= maxEdge. */
    fun sampleSizeFor(width: Int, height: Int, maxEdge: Int = MAX_EDGE_PX): Int {
        val longest = max(width, height)
        if (longest <= 0) return 1
        var s = 1
        while (longest / (s * 2) >= maxEdge) s *= 2
        return s
    }

    /** Final (w, h): unchanged when already within maxEdge, else aspect-preserving fit. */
    fun targetSize(width: Int, height: Int, maxEdge: Int = MAX_EDGE_PX): Pair<Int, Int> {
        val longest = max(width, height)
        if (longest <= maxEdge || longest <= 0) return width to height
        val k = maxEdge.toDouble() / longest
        return max(1, (width * k).roundToInt()) to max(1, (height * k).roundToInt())
    }

    /** Rotation/flip matrix for an EXIF orientation value, or null for "normal". */
    fun exifMatrix(orientation: Int): Matrix? {
        val m = Matrix()
        when (orientation) {
            ExifInterface.ORIENTATION_ROTATE_90 -> m.postRotate(90f)
            ExifInterface.ORIENTATION_ROTATE_180 -> m.postRotate(180f)
            ExifInterface.ORIENTATION_ROTATE_270 -> m.postRotate(270f)
            ExifInterface.ORIENTATION_FLIP_HORIZONTAL -> m.postScale(-1f, 1f)
            ExifInterface.ORIENTATION_FLIP_VERTICAL -> m.postScale(1f, -1f)
            ExifInterface.ORIENTATION_TRANSPOSE -> { m.postRotate(90f); m.postScale(-1f, 1f) }
            ExifInterface.ORIENTATION_TRANSVERSE -> { m.postRotate(270f); m.postScale(-1f, 1f) }
            else -> return null
        }
        return m
    }

    /** Why an image couldn't be prepared -- shown verbatim in the REA output box. */
    class ImagePrepException(message: String, cause: Throwable? = null) : Exception(message, cause)

    /**
     * Pass 1: image dimensions only. NOTE: with inJustDecodeBounds=true,
     * BitmapFactory.decodeStream() ALWAYS returns null by design -- the answer
     * is in outWidth/outHeight. (4.80 treated that null as "undecodable", so
     * every camera/gallery photo was dropped before upload.)
     */
    fun readBounds(
        open: () -> InputStream?,
        decode: (InputStream, BitmapFactory.Options) -> Unit = { s, o -> BitmapFactory.decodeStream(s, null, o) },
    ): Pair<Int, Int> {
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        val stream = open() ?: throw ImagePrepException("couldn't open the image (no input stream)")
        stream.use { decode(it, bounds) }
        if (bounds.outWidth <= 0 || bounds.outHeight <= 0) {
            throw ImagePrepException("not a decodable image (${bounds.outMimeType ?: "unknown type"})")
        }
        return bounds.outWidth to bounds.outHeight
    }

    private fun readOrientation(context: Context, uri: Uri): Int = try {
        context.contentResolver.openInputStream(uri)?.use {
            ExifInterface(it).getAttributeInt(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL)
        } ?: ExifInterface.ORIENTATION_NORMAL
    } catch (_: Exception) {
        ExifInterface.ORIENTATION_NORMAL   // no/odd EXIF: just don't rotate
    }

    /**
     * Upright, size-capped JPEG bytes for [uri]. Two-pass decode (bounds, then
     * inSampleSize so the decoded bitmap is ~1600-3200 px, never a full 50 MP
     * frame); on OutOfMemoryError retries once at double the subsampling.
     * Throws [ImagePrepException] with a human-readable reason.
     */
    fun prepareJpeg(context: Context, uri: Uri): ByteArray {
        val cr = context.contentResolver
        val (w, h) = readBounds({ cr.openInputStream(uri) })
        var sample = sampleSizeFor(w, h)
        var bmp: Bitmap? = null
        for (attempt in 0..1) {
            try {
                val opts = BitmapFactory.Options().apply { inSampleSize = sample }
                bmp = cr.openInputStream(uri)?.use { BitmapFactory.decodeStream(it, null, opts) }
                break
            } catch (oom: OutOfMemoryError) {
                if (attempt == 1) throw ImagePrepException("out of memory decoding a ${w}x$h image", oom)
                sample *= 2
            }
        }
        var cur = bmp ?: throw ImagePrepException("couldn't decode the ${w}x$h image")
        try {
            exifMatrix(readOrientation(context, uri))?.let { m ->
                val upright = Bitmap.createBitmap(cur, 0, 0, cur.width, cur.height, m, true)
                if (upright !== cur) cur.recycle()
                cur = upright
            }
            val (tw, th) = targetSize(cur.width, cur.height)
            if (tw != cur.width || th != cur.height) {
                val scaled = Bitmap.createScaledBitmap(cur, tw, th, true)
                if (scaled !== cur) cur.recycle()
                cur = scaled
            }
            val bos = ByteArrayOutputStream()
            if (!cur.compress(Bitmap.CompressFormat.JPEG, JPEG_QUALITY, bos) || bos.size() == 0) {
                throw ImagePrepException("JPEG encoding failed")
            }
            return bos.toByteArray()
        } catch (oom: OutOfMemoryError) {
            throw ImagePrepException("out of memory preparing the ${w}x$h image", oom)
        } finally {
            cur.recycle()
        }
    }

    fun cameraDir(context: Context): File =
        File(context.cacheDir, CAMERA_CACHE_DIR).apply { mkdirs() }

    fun newCameraFile(context: Context): File =
        File(cameraDir(context), "rea-${System.currentTimeMillis()}.jpg")

    /** Drop leftovers (a crash or cancelled capture) older than an hour. */
    fun pruneStale(context: Context, now: Long = System.currentTimeMillis()) {
        cameraDir(context).listFiles()?.forEach { f ->
            if (now - f.lastModified() > STALE_MS) f.delete()
        }
    }
}
