package com.gremlin.app.local

import android.app.AlertDialog
import android.content.Context
import android.media.MediaPlayer
import android.view.GestureDetector
import android.view.Gravity
import android.view.MotionEvent
import android.view.ScaleGestureDetector
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.VideoView
import org.json.JSONObject
import java.io.File
import kotlin.math.abs

/**
 * Full-width inline gallery viewer controller supporting photos (pinch-to-zoom, swipe),
 * animated GIFs, and looping short video clips with mute/play controls and caption tags.
 */
class PrivateGalleryOverlay(
    private val context: Context,
    private val galleryFrame: FrameLayout,
    private val imageView: ImageView,
    private val videoView: VideoView,
    private val barView: LinearLayout,
    private val captionView: TextView,
    private val muteBtn: Button,
    private val pinBtn: Button,
    private val loadCaptions: () -> JSONObject,
    private val saveCaption: (path: String, caption: String) -> Unit,
    private val onStatus: (String) -> Unit
) {
    private var pics: List<String> = emptyList()
    private var idx = 0
    private var owner = 0
    private var zoomScale = 1f
    private var isMuted = true
    private var isPaused = false
    private var activePlayer: MediaPlayer? = null
    private var currentDurationLabel = ""

    private val scaleDetector = ScaleGestureDetector(context, object : ScaleGestureDetector.SimpleOnScaleGestureListener() {
        override fun onScale(detector: ScaleGestureDetector): Boolean {
            zoomScale = (zoomScale * detector.scaleFactor).coerceIn(1f, 4f)
            imageView.scaleX = zoomScale
            imageView.scaleY = zoomScale
            return true
        }
    })

    private val imageSwipeDetector = GestureDetector(context, object : GestureDetector.SimpleOnGestureListener() {
        override fun onFling(e1: MotionEvent?, e2: MotionEvent, vx: Float, vy: Float): Boolean {
            if (zoomScale > 1.08f || e1 == null) return false
            val dx = e2.x - e1.x
            if (abs(dx) > 65f && abs(vx) > 120f) {
                step(if (dx < 0) 1 else -1)
                return true
            }
            return false
        }

        override fun onDoubleTap(e: MotionEvent): Boolean {
            zoomScale = if (zoomScale > 1.1f) 1f else 2.2f
            imageView.scaleX = zoomScale
            imageView.scaleY = zoomScale
            return true
        }

        override fun onSingleTapConfirmed(e: MotionEvent): Boolean {
            step(1)
            return true
        }
    })

    private val videoGestureDetector = GestureDetector(context, object : GestureDetector.SimpleOnGestureListener() {
        override fun onFling(e1: MotionEvent?, e2: MotionEvent, vx: Float, vy: Float): Boolean {
            if (e1 == null) return false
            val dx = e2.x - e1.x
            if (abs(dx) > 65f && abs(vx) > 120f) {
                step(if (dx < 0) 1 else -1)
                return true
            }
            return false
        }

        override fun onSingleTapConfirmed(e: MotionEvent): Boolean {
            togglePlayPause()
            return true
        }
    })

    init {
        imageView.setOnTouchListener { _, ev ->
            scaleDetector.onTouchEvent(ev)
            if (!scaleDetector.isInProgress) imageSwipeDetector.onTouchEvent(ev)
            true
        }
        videoView.setOnTouchListener { _, ev ->
            videoGestureDetector.onTouchEvent(ev)
            true
        }
        captionView.setOnClickListener { editCurrentCaption() }
        muteBtn.setOnClickListener { toggleMute() }
    }

    fun isVisible(): Boolean = galleryFrame.visibility == View.VISIBLE

    fun currentPath(): String? = pics.getOrNull(idx)

    fun openOrToggle(rawPics: List<String>, newOwner: Int) {
        if (isVisible() && owner == newOwner) {
            close()
            return
        }
        val valid = rawPics.filter { it.isNotEmpty() && File(it).exists() }
        if (valid.isEmpty()) return
        pics = valid
        idx = 0
        owner = newOwner
        zoomScale = 1f
        galleryFrame.visibility = View.VISIBLE
        barView.visibility = View.VISIBLE
        captionView.visibility = View.VISIBLE
        showCurrent()
    }

    private val slideTick = object : Runnable {
        override fun run() {
            if (!isVisible()) return
            step(1)
            galleryFrame.postDelayed(this, 4000)
        }
    }

    /** Auto-advance the album (photo/GIF/clip) every four seconds. */
    fun startSlideshow() {
        galleryFrame.removeCallbacks(slideTick)
        galleryFrame.postDelayed(slideTick, 4000)
    }

    fun pausePlayback() {
        galleryFrame.removeCallbacks(slideTick)
        try {
            if (videoView.visibility == View.VISIBLE && videoView.isPlaying) {
                videoView.pause()
                isPaused = true
                refreshCaption()
            }
        } catch (_: Exception) {}
    }

    fun close() {
        stopVideo()
        PrivateMediaHelper.stopImageAnimation(imageView)
        imageView.setImageDrawable(null)
        zoomScale = 1f
        imageView.scaleX = 1f
        imageView.scaleY = 1f
        imageView.visibility = View.GONE
        galleryFrame.visibility = View.GONE
        barView.visibility = View.GONE
        captionView.visibility = View.GONE
    }

    fun step(delta: Int) {
        if (pics.isEmpty()) return
        zoomScale = 1f
        imageView.scaleX = 1f
        imageView.scaleY = 1f
        idx = ((idx + delta) % pics.size + pics.size) % pics.size
        showCurrent()
    }

    private fun stopVideo() {
        activePlayer = null
        currentDurationLabel = ""
        isPaused = false
        try {
            videoView.stopPlayback()
        } catch (_: Exception) {}
        videoView.visibility = View.GONE
    }

    private fun togglePlayPause() {
        if (videoView.visibility != View.VISIBLE) return
        try {
            if (videoView.isPlaying) {
                videoView.pause()
                isPaused = true
            } else {
                videoView.start()
                isPaused = false
            }
            refreshCaption()
        } catch (_: Exception) {}
    }

    private fun toggleMute() {
        isMuted = !isMuted
        muteBtn.text = if (isMuted) "\ud83d\udd07" else "\ud83d\udd0a"
        val vol = if (isMuted) 0f else 1f
        try {
            activePlayer?.setVolume(vol, vol)
        } catch (_: Exception) {}
    }

    private fun maxGalleryHeightPx(): Int =
        (context.resources.displayMetrics.heightPixels * 0.40f).toInt().coerceAtLeast(220)

    private fun fitVideoAspect(mp: MediaPlayer) {
        val vw = mp.videoWidth
        val vh = mp.videoHeight
        if (vw <= 0 || vh <= 0) return
        val maxW = (galleryFrame.width.takeIf { it > 0 }
            ?: (context.resources.displayMetrics.widthPixels * 0.90f).toInt()).coerceAtLeast(200)
        val maxH = maxGalleryHeightPx()
        val scale = minOf(maxW.toFloat() / vw.toFloat(), maxH.toFloat() / vh.toFloat())
        val targetW = (vw * scale).toInt().coerceAtLeast(120)
        val targetH = (vh * scale).toInt().coerceAtLeast(120)
        videoView.layoutParams = FrameLayout.LayoutParams(targetW, targetH, Gravity.CENTER)
    }

    private fun showCurrent() {
        val path = pics.getOrNull(idx) ?: return
        val kind = PrivateMediaHelper.classifyPath(path)
        currentDurationLabel = ""
        if (kind == PrivateMediaHelper.MediaKind.VIDEO) {
            PrivateMediaHelper.stopImageAnimation(imageView)
            imageView.setImageDrawable(null)
            imageView.visibility = View.GONE
            pinBtn.visibility = View.GONE
            muteBtn.visibility = View.VISIBLE
            muteBtn.text = if (isMuted) "\ud83d\udd07" else "\ud83d\udd0a"
            isPaused = false
            activePlayer = null
            videoView.layoutParams = FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                maxGalleryHeightPx(),
                Gravity.CENTER
            )
            videoView.visibility = View.VISIBLE
            videoView.setOnPreparedListener { mp ->
                activePlayer = mp
                mp.isLooping = true
                val vol = if (isMuted) 0f else 1f
                try { mp.setVolume(vol, vol) } catch (_: Exception) {}
                currentDurationLabel = PrivateMediaHelper.formatDurationMs(mp.duration.toLong())
                fitVideoAspect(mp)
                videoView.start()
                refreshCaption()
            }
            videoView.setOnErrorListener { _, _, _ ->
                onStatus("Couldn't play video clip.")
                true
            }
            try {
                videoView.setVideoPath(path)
            } catch (_: Exception) {
                onStatus("Couldn't open video clip.")
            }
        } else {
            stopVideo()
            muteBtn.visibility = View.GONE
            pinBtn.visibility = View.VISIBLE
            imageView.visibility = View.VISIBLE
            PrivateMediaHelper.bindImageOrGif(imageView, path, animate = true)
        }
        refreshCaption()
    }

    private fun refreshCaption() {
        val path = pics.getOrNull(idx) ?: return
        val caps = loadCaptions()
        val cap = caps.optString(path, "").trim()
        val kind = PrivateMediaHelper.classifyPath(path)
        val tag = when (kind) {
            PrivateMediaHelper.MediaKind.GIF -> "GIF"
            PrivateMediaHelper.MediaKind.VIDEO -> buildString {
                append(if (isPaused) "PAUSED" else "CLIP")
                if (currentDurationLabel.isNotEmpty()) append(" $currentDurationLabel")
            }
            PrivateMediaHelper.MediaKind.PHOTO -> ""
        }
        val prefix = if (tag.isNotEmpty()) "${idx + 1}/${pics.size}  ·  $tag" else "${idx + 1}/${pics.size}"
        val hint = if (kind == PrivateMediaHelper.MediaKind.VIDEO) "tap video to pause/play · tap here to tag" else "tap to edit tag"
        captionView.text = if (cap.isNotEmpty()) {
            "$prefix  ·  $cap  ($hint)"
        } else {
            "$prefix  ·  + Add caption tag"
        }
    }

    fun editCurrentCaption() {
        val path = currentPath() ?: return
        val caps = loadCaptions()
        val et = EditText(context).apply {
            hint = "e.g. rooftop, evening look"
            setText(caps.optString(path, ""))
        }
        AlertDialog.Builder(context)
            .setTitle("Media caption tag")
            .setView(et)
            .setPositiveButton("Save") { _, _ ->
                saveCaption(path, et.text.toString().trim())
                refreshCaption()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }
}
