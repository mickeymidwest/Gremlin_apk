package com.gremlin.app

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ZoidsStatusParserTest {

    private val runningJson = """
        {"ok": true, "running": true, "gate_active": true, "source": "manual", "pid": 4242,
         "current_bout": 2, "total_bouts": 7, "current_target": "text-utils",
         "passed": 1, "failed": 0, "stop_requested": false, "elapsed_s": 212.4,
         "schedule_enabled": true, "pause_mode": "active", "paused_until": null,
         "last_user_chat_ts": 1795947000.5, "active_chat_guard_min": 15.0,
         "last_digest_summary": "Zoids Morning Digest 4/7 passed",
         "started": {"pid": 4242, "log": "/x/manual.log"}}
    """.trimIndent()

    @Test
    fun parsesRunningBattle() {
        val st = ZoidsJsonParser.parseZoidsStatus(runningJson)
        assertTrue(st.running)
        assertEquals("manual", st.source)
        assertEquals(2, st.currentBout)
        assertEquals(7, st.totalBouts)
        assertEquals("text-utils", st.currentTarget)
        assertEquals(1, st.passed)
        assertEquals(212.4, st.elapsedS!!, 1e-9)
        assertTrue(st.scheduleEnabled)
        assertEquals(15, st.guardMinutes)
        assertEquals("Running bout 2/7 — text-utils (1 passed)", ZoidsJsonParser.liveStatusLine(st))
    }

    @Test
    fun idleScheduleOffAndSkipStates() {
        val off = ZoidsJsonParser.parseZoidsStatus(
            """{"ok":true,"running":false,"current_bout":0,"total_bouts":0,"passed":0,"failed":0,"elapsed_s":null,"schedule_enabled":false,"pause_mode":"paused"}""")
        assertFalse(off.running)
        assertFalse(off.scheduleEnabled)
        assertNull(off.elapsedS)
        assertEquals("Idle", ZoidsJsonParser.liveStatusLine(off))
        assertEquals("Skips automatically if you chatted in the last 15 min", ZoidsJsonParser.scheduleSubtitle(off))

        val skip = ZoidsJsonParser.parseZoidsStatus(
            """{"running":false,"schedule_enabled":true,"pause_mode":"skip_tonight","paused_until":"2026-11-30T16:00:00Z"}""")
        assertTrue(skip.scheduleEnabled)
        assertEquals("Skipping the next run (until 2026-11-30T16:00:00Z)", ZoidsJsonParser.scheduleSubtitle(skip))
    }

    @Test
    fun stoppingNightlyAndMissingFieldsDefaultSafely() {
        val stopping = ZoidsJsonParser.parseZoidsStatus(
            """{"running":true,"stop_requested":true,"current_bout":3,"total_bouts":7}""")
        assertEquals("Stopping…", ZoidsJsonParser.liveStatusLine(stopping))

        val nightly = ZoidsJsonParser.parseZoidsStatus(
            """{"running":true,"source":"nightly","current_bout":0,"total_bouts":8,"passed":0}""")
        assertEquals("Running bout 1/8 (0 passed) (4 AM run)", ZoidsJsonParser.liveStatusLine(nightly))

        val empty = ZoidsJsonParser.parseZoidsStatus("{}")
        assertFalse(empty.running)
        assertTrue(empty.scheduleEnabled)          // absent -> default ON
        assertEquals("active", empty.pauseMode)
    }

    @Test
    fun idleAfterStopOrCrashIsStartableAndExplained() {
        // Old servers reported stop_requested=true while idle; the line must still read Idle.
        val staleStop = ZoidsJsonParser.parseZoidsStatus(
            """{"running":false,"stop_requested":true,"stopped_early":true}""")
        assertFalse(staleStop.running)
        assertEquals("Idle (last battle stopped early)", ZoidsJsonParser.liveStatusLine(staleStop))

        val crashed = ZoidsJsonParser.parseZoidsStatus(
            """{"running":false,"stop_requested":false,"last_error":"battle exited with code 3: Traceback"}""")
        assertEquals("Idle \u2014 last battle failed: battle exited with code 3: Traceback",
            ZoidsJsonParser.liveStatusLine(crashed))
    }

    @Test
    fun parsesConflictErrorBody() {
        val st = ZoidsJsonParser.parseZoidsStatus(
            """{"ok":false,"error":"a Zoids battle is already running","running":true,"current_bout":1,"total_bouts":7}""")
        assertEquals("a Zoids battle is already running", st.error)
        assertTrue(st.running)
    }
}
