package com.gremlin.app

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class BuildsCleanupParserTest {

    @Test
    fun parsesBuildsListResponseWithIdAndVersion() {
        val raw = """
            {
              "builds": [
                {
                  "id": "magic-4-76",
                  "name": "magic-4-76",
                  "goal": "Android APK v4.76",
                  "version": "4.76 (36)",
                  "size_bytes": 33554432,
                  "file_count": 1,
                  "too_big": false,
                  "single_file": "magic-4.76.apk"
                },
                {
                  "id": "cli-tool",
                  "name": "cli-tool",
                  "goal": "Python CLI utility",
                  "version": "",
                  "size_bytes": 12288,
                  "file_count": 4,
                  "too_big": false,
                  "single_file": ""
                }
              ]
            }
        """.trimIndent()

        val (items, err) = BuildsJsonParser.parseBuildsListResponse(raw)
        assertNull(err)
        assertEquals(2, items.size)
        assertEquals("magic-4-76", items[0].id)
        assertEquals("4.76 (36)", items[0].version)
        assertTrue(items[0].isApk)
        assertEquals(33554432L, items[0].sizeBytes)

        assertEquals("cli-tool", items[1].name)
        assertFalse(items[1].isApk)
        assertEquals(4, items[1].fileCount)
    }

    @Test
    fun parsesClearBuildsAndDeleteBuildResponses() {
        val clearJson = """
            {
              "ok": true,
              "deleted": ["magic-4-71", "magic-4-72", "magic-4-73", "magic-4-74", "magic-apk"],
              "deleted_count": 5,
              "freed_bytes": 149212365,
              "remaining": 1,
              "builds": [
                {
                  "id": "magic-4-76",
                  "name": "magic-4-76",
                  "goal": "Android APK",
                  "version": "4.76 (36)",
                  "size_bytes": 33554432,
                  "file_count": 1,
                  "too_big": false,
                  "single_file": "magic-4.76.apk"
                }
              ]
            }
        """.trimIndent()

        val clearRes = BuildsJsonParser.parseMutationResponse(clearJson, httpOk = true, httpCode = 200)
        assertTrue(clearRes.ok)
        assertNull(clearRes.error)
        assertEquals(5, clearRes.deletedCount)
        assertEquals(5, clearRes.deleted.size)
        assertEquals(149212365L, clearRes.freedBytes)
        assertEquals(1, clearRes.remaining)
        assertEquals(1, clearRes.builds.size)
        assertEquals("magic-4-76", clearRes.builds[0].name)
        assertEquals("Cleared 5 builds • Freed 142.3 MB", BuildsJsonParser.formatSummaryToast(clearRes))

        val delErrJson = """{"ok": false, "error": "no build named 'ghost'"}"""
        val errRes = BuildsJsonParser.parseMutationResponse(delErrJson, httpOk = false, httpCode = 404)
        assertFalse(errRes.ok)
        assertEquals("no build named 'ghost'", errRes.error)
    }
}
