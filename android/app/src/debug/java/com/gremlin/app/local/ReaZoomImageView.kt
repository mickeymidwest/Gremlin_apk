package com.gremlin.app.local

import android.annotation.SuppressLint
import android.content.Context
import android.graphics.Matrix
import android.graphics.RectF
import android.view.GestureDetector
import android.view.MotionEvent
import android.view.ScaleGestureDetector
import androidx.appcompat.widget.AppCompatImageView

/**
 * Full-screen viewer for REA annotated scans: pinch to zoom (1x-6x), drag to
 * pan, double-tap to toggle 2.5x / fit. Kept tiny on purpose -- no library.
 */
class ReaZoomImageView(context: Context) : AppCompatImageView(context) {
    private val m = Matrix()
    private var minScale = 1f
    private var curScale = 1f
    private val maxZoom = 6f

    init {
        scaleType = ScaleType.MATRIX
    }

    private val scaler = ScaleGestureDetector(context, object : ScaleGestureDetector.SimpleOnScaleGestureListener() {
        override fun onScale(d: ScaleGestureDetector): Boolean {
            val target = (curScale * d.scaleFactor).coerceIn(minScale, minScale * maxZoom)
            val f = target / curScale
            m.postScale(f, f, d.focusX, d.focusY)
            curScale = target
            clampAndApply()
            return true
        }
    })

    private val gestures = GestureDetector(context, object : GestureDetector.SimpleOnGestureListener() {
        override fun onScroll(e1: MotionEvent?, e2: MotionEvent, dx: Float, dy: Float): Boolean {
            m.postTranslate(-dx, -dy)
            clampAndApply()
            return true
        }

        override fun onDoubleTap(e: MotionEvent): Boolean {
            if (curScale > minScale * 1.05f) fit() else {
                val f = 2.5f
                m.postScale(f, f, e.x, e.y)
                curScale = minScale * f
                clampAndApply()
            }
            return true
        }
    })

    override fun onSizeChanged(w: Int, h: Int, oldw: Int, oldh: Int) {
        super.onSizeChanged(w, h, oldw, oldh)
        fit()
    }

    private fun fit() {
        val dr = drawable ?: return
        if (width == 0 || height == 0) return
        val dw = dr.intrinsicWidth.toFloat()
        val dh = dr.intrinsicHeight.toFloat()
        minScale = minOf(width / dw, height / dh)
        curScale = minScale
        m.reset()
        m.postScale(minScale, minScale)
        m.postTranslate((width - dw * minScale) / 2f, (height - dh * minScale) / 2f)
        imageMatrix = m
    }

    private fun clampAndApply() {
        val dr = drawable ?: return
        val r = RectF(0f, 0f, dr.intrinsicWidth.toFloat(), dr.intrinsicHeight.toFloat())
        m.mapRect(r)
        var dx = 0f
        var dy = 0f
        if (r.width() <= width) dx = (width - r.width()) / 2f - r.left
        else if (r.left > 0) dx = -r.left
        else if (r.right < width) dx = width - r.right
        if (r.height() <= height) dy = (height - r.height()) / 2f - r.top
        else if (r.top > 0) dy = -r.top
        else if (r.bottom < height) dy = height - r.bottom
        m.postTranslate(dx, dy)
        imageMatrix = m
    }

    @SuppressLint("ClickableViewAccessibility")
    override fun onTouchEvent(event: MotionEvent): Boolean {
        scaler.onTouchEvent(event)
        if (!scaler.isInProgress) gestures.onTouchEvent(event)
        return true
    }
}
