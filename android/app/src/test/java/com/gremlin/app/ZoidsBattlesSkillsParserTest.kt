package com.gremlin.app

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ZoidsBattlesSkillsParserTest {

    @Test
    fun parseBattleStatusHandlesActiveAndSkippedStates() {
        val raw = """
            {
              "ok": true,
              "paused": true,
              "mode": "skip_tonight",
              "paused_until": "2026-11-26T08:00:00Z",
              "reason": "Skipped 24h from app",
              "last_digest": "Zoids Morning Digest: 2/2 passed (100%)",
              "verified_exemplars": 4,
              "last_run": {
                "bouts_attempted": 2,
                "bouts_passed": 2,
                "pass_rate": 1.0,
                "first_try_passes": 2,
                "repaired_passes": 0
              }
            }
        """.trimIndent()
        val st = ZoidsJsonParser.parseBattleStatus(raw)
        assertTrue(st.paused)
        assertEquals("skip_tonight", st.mode)
        assertEquals("2026-11-26T08:00:00Z", st.pausedUntil)
        assertEquals(2, st.boutsPassed)
        assertEquals(2, st.boutsAttempted)
        assertEquals(1.0, st.passRate!!, 0.0001)
        assertEquals(4, st.verifiedExemplars)
    }

    @Test
    fun parseSkillsListExtractsCountsStatusesAndNullableScore() {
        val raw = """
            {
              "ok": true,
              "counts": {"all": 3, "passed": 1, "failed": 1, "draft": 1, "trashed": 2},
              "items": [
                {
                  "id": "alpha.yaml",
                  "filename": "alpha.yaml",
                  "title": "alpha",
                  "status": "passed",
                  "raw_status": "active",
                  "category": "pybugs",
                  "pass_count": 3,
                  "fail_count": 0,
                  "score": 0.85,
                  "chars": 320,
                  "updated_at": 1234.0,
                  "preview": "Inspect failure",
                  "content": "name: alpha\nstatus: active"
                },
                {
                  "id": "_deprecated__beta.yaml",
                  "filename": "_deprecated/beta.yaml",
                  "title": "beta",
                  "status": "failed",
                  "raw_status": "deprecated",
                  "category": "cfuzz",
                  "pass_count": 0,
                  "fail_count": 4,
                  "score": null,
                  "chars": 210,
                  "updated_at": 1200.0,
                  "preview": "Broken pattern",
                  "content": "name: beta"
                }
              ]
            }
        """.trimIndent()
        val res = ZoidsJsonParser.parseSkillsList(raw)
        assertEquals(3, res.counts.all)
        assertEquals(1, res.counts.passed)
        assertEquals(1, res.counts.failed)
        assertEquals(1, res.counts.draft)
        assertEquals(2, res.counts.trashed)
        assertEquals(2, res.items.size)
        assertEquals(0.85, res.items[0].score!!, 0.0001)
        assertNull(res.items[1].score)
        assertEquals("failed", res.items[1].status)
        assertTrue(res.items[0].content.contains("status: active"))
        assertFalse(res.items[0].content.isEmpty())
    }

    @Test
    fun activityMainXmlHasSingleBottomBarAndNoDuplicateTopOrInputButtons() {
        val candidates = listOf(
            java.io.File("src/main/res/layout/activity_main.xml"),
            java.io.File("app/src/main/res/layout/activity_main.xml"),
            java.io.File("android/app/src/main/res/layout/activity_main.xml"),
        )
        val layoutFile = candidates.firstOrNull { it.isFile }
        org.junit.Assert.assertNotNull("activity_main.xml must be readable from test working dir", layoutFile)
        val xml = layoutFile!!.readText()

        // Bottom bar must contain all 4 tabs
        assertTrue(xml.contains("@+id/chats_button"))
        assertTrue(xml.contains("android:text=\"Chats\""))
        assertTrue(xml.contains("@+id/attach_button"))
        assertTrue(xml.contains("android:text=\"Attach\""))
        assertTrue(xml.contains("@+id/builds_button"))
        assertTrue(xml.contains("android:text=\"Builds\""))
        assertTrue(xml.contains("@+id/settings_button"))
        assertTrue(xml.contains("android:text=\"Settings\""))

        // None of the removed duplicate top-bar or inline input-bar buttons may exist
        assertFalse("Top-left hamburger drawer_button must be removed", xml.contains("@+id/drawer_button"))
        assertFalse("Top-right search_threads_button must be removed", xml.contains("@+id/search_threads_button"))
        assertFalse("Top-right more_button overflow must be removed", xml.contains("@+id/more_button"))
        assertFalse("Inline input_attach_button paperclip must be removed", xml.contains("@+id/input_attach_button"))
    }

    @Test
    fun parseCreatedSkillExtractsCreatedCardAndUpdatedCounts() {
        val raw = """
            {
              "ok": true,
              "counts": {"all": 10, "passed": 6, "failed": 1, "draft": 3, "trashed": 0},
              "skill": {
                "id": "verify-gradle.yaml",
                "filename": "verify-gradle.yaml",
                "title": "verify-gradle",
                "status": "passed",
                "raw_status": "active",
                "category": "android",
                "pass_count": 0,
                "fail_count": 0,
                "score": null,
                "chars": 280,
                "updated_at": 1795590000.0,
                "preview": "Run compileDebugKotlin first",
                "content": "name: verify-gradle"
              }
            }
        """.trimIndent()
        val (skill, counts) = ZoidsJsonParser.parseCreatedSkill(raw)
        assertEquals("verify-gradle", skill.title)
        assertEquals("passed", skill.status)
        assertEquals("android", skill.category)
        assertEquals(10, counts.all)
        assertEquals(6, counts.passed)
    }
}
