package com.gremlin.app.local

import android.app.Activity
import android.content.Intent
import android.widget.LinearLayout
import com.google.android.material.button.MaterialButton
import com.gremlin.app.R

/** Local build only (never committed): adds per-box rows to Settings' menu card. */
object LocalExtras {
    @JvmStatic
    fun addSettings(activity: Activity) {
        row(activity, "Private mode", PrivateChatActivity::class.java)
        row(activity, "Zero-Day Lab", DrillActivity::class.java)
        row(activity, "REA Mode", ReaActivity::class.java)
    }

    @JvmStatic
    fun addMoreMenu(activity: Activity, menu: android.widget.PopupMenu) {
        menu.menu.add("REA Mode")
        menu.menu.add("Private mode")
        menu.menu.add("Zero-Day Lab")
    }

    @JvmStatic
    fun handleMoreMenuItem(activity: Activity, title: String): Boolean {
        return when (title) {
            "REA Mode" -> {
                activity.startActivity(Intent(activity, ReaActivity::class.java))
                true
            }
            "Private mode" -> {
                activity.startActivity(Intent(activity, PrivateChatActivity::class.java))
                true
            }
            "Zero-Day Lab" -> {
                activity.startActivity(Intent(activity, DrillActivity::class.java))
                true
            }
            else -> false
        }
    }

    private fun row(activity: Activity, label: String, target: Class<*>) {
        val anchor = activity.findViewById<android.view.View>(R.id.open_builds_button) ?: return
        val parent = anchor.parent as? LinearLayout ?: return
        val d = activity.resources.displayMetrics.density
        val b = MaterialButton(activity, null, 0).apply {
            text = label
            isAllCaps = false
            setBackgroundResource(R.drawable.bg_row)
            setTextColor(activity.getColor(R.color.magic_text_primary))
            gravity = android.view.Gravity.START or android.view.Gravity.CENTER_VERTICAL
            setPadding((16 * d).toInt(), 0, (16 * d).toInt(), 0)
            minHeight = (48 * d).toInt()
            setOnClickListener { activity.startActivity(Intent(activity, target)) }
        }
        val lp = LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT)
        lp.topMargin = (6 * d).toInt()
        parent.addView(b, parent.indexOfChild(anchor) + 1, lp)
    }
}
