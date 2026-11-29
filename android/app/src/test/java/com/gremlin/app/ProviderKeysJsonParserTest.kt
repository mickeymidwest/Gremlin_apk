package com.gremlin.app

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ProviderKeysJsonParserTest {

    private val snapshotJson = """
        {
          "ok": true,
          "providers": {
            "venice": {
              "provider": "venice",
              "label": "Venice AI",
              "configured": true,
              "source": "vault",
              "masked_key": "VENI…7pDm",
              "model": "deepseek-v4-1-flash-1017-uncensored",
              "default_model": "deepseek-v4-1-flash-1017-uncensored",
              "head": "venice-coder",
              "base_url": "https://api.venice.ai/api/v1",
              "env_var": "VENICE_API_KEY",
              "updated": 1795918442.5
            }
          },
          "cloud_coding_config": {"mode": "review_only", "provider": "venice", "allow_zoids": false},
          "modes": ["off", "assist", "review_only"],
          "provider_choices": ["auto", "venice"]
        }
    """.trimIndent()

    @Test
    fun parsesMaskedProviderAndConfig() {
        val snap = ProviderKeysJsonParser.parseSnapshot(snapshotJson)
        val v = snap.providers["venice"]!!
        assertTrue(v.configured)
        assertEquals("Venice AI", v.label)
        assertEquals("VENI…7pDm", v.maskedKey)
        assertEquals("vault", v.source)
        assertEquals("deepseek-v4-1-flash-1017-uncensored", v.model)
        assertEquals("review_only", snap.config.mode)
        assertEquals("venice", snap.config.provider)
        assertFalse(snap.config.allowZoids)
        assertEquals("Saved · VENI…7pDm", ProviderKeysJsonParser.statusPill(v))
    }

    @Test
    fun unconfiguredAndMissingDefaultSafely() {
        val raw = """{"ok":true,"providers":{"venice":{"provider":"venice","configured":false,"source":"none","masked_key":"","model":"m","default_model":"m","updated":null}}}"""
        val snap = ProviderKeysJsonParser.parseSnapshot(raw)
        assertFalse(snap.providers["venice"]!!.configured)
        assertEquals("Not set", ProviderKeysJsonParser.statusPill(snap.providers["venice"]))
        assertEquals("off", snap.config.mode)          // absent config -> safe default
        assertEquals("auto", snap.config.provider)
        assertEquals("Not set", ProviderKeysJsonParser.statusPill(null))
        assertTrue(ProviderKeysJsonParser.parseSnapshot("{}").providers.isEmpty())
    }

    @Test
    fun parsesKeyTestResults() {
        val ok = ProviderKeysJsonParser.parseTestResult(
            """{"provider":"venice","ok":true,"status_code":200,"latency_ms":499.0,"balance_usd":12.5,"detail":"key accepted","error":null,"balances":{"USD":12.5}}""")
        assertTrue(ok.ok)
        assertEquals(200, ok.statusCode)
        assertEquals(12.5, ok.balanceUsd!!, 1e-9)
        assertEquals("✓ key accepted · $12.50 · 499 ms", ProviderKeysJsonParser.testSummary(ok))

        val bad = ProviderKeysJsonParser.parseTestResult(
            """{"provider":"venice","ok":false,"status_code":401,"latency_ms":120.0,"balance_usd":null,"detail":"key rejected (401)","error":null}""")
        assertFalse(bad.ok)
        assertNull(bad.balanceUsd)
        assertEquals("✗ key rejected (401) · 120 ms · HTTP 401", ProviderKeysJsonParser.testSummary(bad))

        val net = ProviderKeysJsonParser.parseTestResult(
            """{"provider":"venice","ok":false,"status_code":null,"latency_ms":null,"balance_usd":null,"detail":"","error":"ConnectError: timed out"}""")
        assertNull(net.statusCode)
        assertEquals("✗ ConnectError: timed out", ProviderKeysJsonParser.testSummary(net))
    }

    @Test
    fun modeLabelsMatchServerValues() {
        assertEquals(listOf("off", "review_only", "assist"), ProviderKeysJsonParser.MODE_LABELS.keys.toList())
        assertEquals("Review + Escalate", ProviderKeysJsonParser.MODE_LABELS["assist"])
        assertEquals(listOf("auto", "venice"), ProviderKeysJsonParser.PROVIDER_LABELS.keys.toList())
    }
}
