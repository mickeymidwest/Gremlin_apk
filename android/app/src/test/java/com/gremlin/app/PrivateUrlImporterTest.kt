package com.gremlin.app

import com.gremlin.app.local.PrivateUrlImporter
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** Offline fixtures mirroring Babepedia profile markup and a Nifty text page. */
class PrivateUrlImporterTest {

    private val babepediaPage = """
        <html><head><title>Alexa Grace - Free nude pics</title></head><body>
        <h1 id="babename">Alexa Grace</h1>
        <div id="personal-info-block"><div class="info-item"><span class="label">Age:</span>
        <span class="value">32 years old</span></div>
        <div class="info-item"><span class="label">Birthplace:</span>
        <span class="value">Red Bank, New Jersey, <a href="#">United States (#3512)</a></span></div>
        <div class="info-item"><span class="label">Nationality:</span>
        <span class="value">(American)</span></div>
        <div class="info-item"><span class="label">Hair color:</span>
        <span class="value">Blonde</span></div>
        <div class="info-item"><span class="label">Eye color:</span>
        <span class="value">Hazel</span></div>
        <div class="info-item"><span class="label">Height:</span>
        <span class="value">5'10\" (or 177 cm)</span></div>
        <div class="info-item"><span class="label">Body type:</span>
        <span class="value">Slim</span></div>
        <div class="info-item"><span class="label">Measurements:</span>
        <span class="value">32-23-37 in</span></div>
        <div class="info-item"><span class="label">Tattoos:</span>
        <span class="value">None</span></div>
        <div class="info-item"><span class="label">Piercings:</span>
        <span class="value">Navel</span></div>
        <div class="info-item"><span class="label">Ethnicity:</span>
        <span class="value">Caucasian</span></div>
        </div>
        <p id="biotext">Alexa Grace is an American model and adult performer.
        She lives in Los Angeles.</p>
        <img class="thumbnail thumb1" width=250 height=350 src="/pics/Alexa%20Grace_thumb3.jpg">
        <img class="thumbnail thumb2" width=250 height=350 src="/pics/Alexa%20Grace2_thumb3.jpg">
        <div data-src="/galleries-thumbs/Some-Gallery/0027-01.jpg"></div>
        </body></html>
    """.trimIndent()

    private val niftyStory = """
        Date: Thu, 29 Oct 2026 21:52:57 +0000
        From: wayne@example.com
        Subject: Emma and Jenny (lesbian, Incest)

        This story is a work of fiction and contains explicit sexual acts.

        Note: Remember to donate to Nifty.org.
        https://donate.nifty.org/

        Emma and Jenny

        By Wayne Irving

        16 year old Emma slipped the bedroom door shut, listening for Mom and Dad
        down the hall. 15 year old Jenny was already on the bed.
    """.trimIndent()

    @Test
    fun babepediaProfileMapsToPersonaFields() {
        val page = PrivateUrlImporter.extractBioAndImages(
            "https://www.babepedia.com/babe/Alexa_Grace", babepediaPage
        )
        val bio = page.bioText
        assertEquals("Alexa Grace", page.title)
        assertTrue(bio.contains("Name: Alexa Grace"))
        assertTrue(bio.contains("Age: 32"))
        assertTrue(bio.contains("Country: United States"))
        assertTrue(bio.contains("Hair: Blonde"))
        assertTrue(bio.contains("Eyes: Hazel"))
        assertTrue(bio.contains("Height: 5'10"))
        assertTrue(bio.contains("Build: Slim, 32-23-37"))
        assertTrue(bio.contains("Marks: Navel"))
        assertTrue(bio.contains("Ethnicity: Caucasian"))
        assertTrue(bio.contains("Extras:"))
        assertTrue(bio.contains("Scenario: Alexa Grace is a 32-year-old American woman"))
        assertFalse(bio.contains("None"))
        assertTrue(page.imageUrls.contains("https://www.babepedia.com/pics/Alexa%20Grace.jpg"))
        assertTrue(page.imageUrls.contains("https://www.babepedia.com/pics/Alexa%20Grace2.jpg"))
        assertTrue(page.imageUrls.any { it.contains("galleries-thumbs") })
        assertTrue(page.storyText.isEmpty())
    }

    @Test
    fun niftyStoryBeatsAreExtractedWithoutPreamble() {
        val page = PrivateUrlImporter.extractBioAndImages(
            "https://www.nifty.org/nifty/lesbian/incest/emma-and-jenny", niftyStory
        )
        assertEquals("Emma and Jenny", page.title)
        val story = page.storyText
        assertTrue(story.contains("Title: Emma and Jenny"))
        assertTrue(story.contains("Author: Wayne Irving"))
        assertTrue(story.contains("Tags: lesbian, Incest"))
        assertTrue(story.startsWith("Title:"))
        assertTrue(story.contains("16 year old Emma slipped the bedroom door shut"))
        assertFalse(story.contains("donate.nifty.org"))
        assertFalse(story.contains("Subject:"))
        assertTrue(page.bioText.startsWith("Scenario: "))
        assertTrue(page.bioText.contains("Jenny was already on the bed"))
    }

    @Test
    fun siteDetection() {
        assertTrue(PrivateUrlImporter.isBabepediaUrl("https://www.babepedia.com/babe/X"))
        assertTrue(PrivateUrlImporter.isNiftyUrl("https://www.nifty.org/nifty/lesbian/incest/x"))
        assertFalse(PrivateUrlImporter.isNiftyUrl("https://www.nifty.com/x"))
    }
}
