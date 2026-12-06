package com.gremlin.app.local

import android.app.Service
import android.content.Context
import android.content.Intent
import android.os.IBinder
import org.json.JSONObject

/**
 * Box-local Service so swipe-away from Recents (`onTaskRemoved`) wipes the active
 * desktop private session when the user enables that setting (#37).
 */
class PrivateWipeService : Service() {
    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int = START_NOT_STICKY

    override fun onTaskRemoved(rootIntent: Intent?) {
        val priv = getSharedPreferences("magic_private", Context.MODE_PRIVATE)
        if (priv.getBoolean("wipe_on_task_removed", false)) {
            val conn = getSharedPreferences("magic_prefs", Context.MODE_PRIVATE)
            Thread {
                PrivateApiClient(conn).call("/private/end", "POST", JSONObject().put("hard_forget", true))
                stopSelf()
            }.start()
        } else {
            stopSelf()
        }
        super.onTaskRemoved(rootIntent)
    }
}
