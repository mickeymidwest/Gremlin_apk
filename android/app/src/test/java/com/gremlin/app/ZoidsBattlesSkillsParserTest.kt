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
}
