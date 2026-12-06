package com.gremlin.app.local

import org.json.JSONArray
import org.json.JSONObject

/**
 * Cleanly parses imported .docx / .txt persona files into exact menu fields
 * (Looks, Scene & Tastes, Personality, Second/Third Girl, About You, and Scenario)
 * instead of dumping everything into Scenario.
 */
object PrivatePersonaParser {

    data class ParsedCharacterDraft(
        var age: String = "",
        var country: String = "",
        var height: String = "",
        var build: String = "",
        var hair: String = "",
        var skin: String = "",
        var eyes: String = "",
        var clothes: String = "",
        var setting: String = "",
        var kinks: String = "",
        var extras: String = "",
        var walkGait: String = "",
        var posture: String = "",
        var handHabits: String = "",
        var eyeContact: String = "",
        var breathingTells: String = "",
        var enteringBeat: String = "",
        var touchStyle: String = "",
        var arousalTells: String = "",
        var sittingHabits: String = "",
        var footwearStyle: String = "",
        var hairPhysics: String = "",
        var distinctiveMarks: String = "",
        var voiceTexture: String = "",
        var layerOuter: String = "",
        var layerTop: String = "",
        var layerBottom: String = "",
        var layerUnder: String = "",
        var layerFootwear: String = "",
        var makeupCondition: String = ""
    )

    data class ParsedSecondaryDraft(
        var name: String = "",
        var preset: String = "",
        var dynamic: String = "",
        var description: String = "",
        var character: ParsedCharacterDraft = ParsedCharacterDraft()
    )

    data class ParsedPersonaDraft(
        var name: String = "",
        var relation: String = "",
        var address: String = "",
        var relatedTo: String = "",
        var folder: String = "",
        var preset: String = "Flirty",
        var traitWeights: String = "",
        var verbalTics: String = "",
        var howYouMet: String = "",
        var hardNo: String = "",
        var bannedCliches: String = "",
        var narration: Int = 0,
        var cadence: String = "",
        var description: String = "",
        var scenario: String = "",
        var character: ParsedCharacterDraft = ParsedCharacterDraft(),
        var second: ParsedSecondaryDraft? = null,
        var third: ParsedSecondaryDraft? = null
    )

    private val presetKeywords = linkedMapOf(
        "Flirty" to listOf("flirty", "teasing", "tease", "seductive", "coquettish"),
        "Romantic" to listOf("romantic", "tender", "affectionate", "passionate", "loving"),
        "Dominant" to listOf("dominant", "commanding", "bossy", "assertive", "controlling", "strict"),
        "Submissive" to listOf("submissive", "obedient", "shy", "yielding", "eager to please"),
        "Playful" to listOf("playful", "mischievous", "bubbly", "fun", "witty", "sarcastic"),
        "Dark & intense" to listOf("dark", "intense", "possessive", "brooding", "dangerous", "obsidian"),
        "Sweet & caring" to listOf("sweet", "caring", "gentle", "warm", "nurturing", "kind")
    )

    fun matchPresets(raw: String, availableKeys: Collection<String> = presetKeywords.keys): String {
        val low = raw.trim().lowercase()
        if (low.isEmpty()) return "Flirty"
        val hits = ArrayList<String>()
        for (k in availableKeys) {
            if (k == "Custom") continue
            val kl = k.lowercase()
            val kwMatch = presetKeywords[k]?.any { kw -> low.contains(kw) } == true
            if (low.contains(kl) || low.contains(kl.substringBefore(" ")) || kwMatch) {
                hits.add(k)
            }
        }
        return if (hits.isEmpty()) "Flirty" else hits.joinToString(", ")
    }

    private fun canonicalKey(rawLabel: String): String {
        val k = rawLabel.trim().lowercase().replace(Regex("\\s+"), " ")
        return when (k) {
            "name", "character", "character name", "persona", "girl", "first name" -> "name"
            "folder", "category", "tag", "tags" -> "folder"
            "preset", "personality", "vibe", "archetype", "traits" -> "preset"
            "trait weights", "weights", "mix" -> "trait_weights"
            "verbal tics", "tics", "speech", "speech quirks", "quirks", "catchphrase", "voice" -> "verbal_tics"
            "how you met", "met", "backstory", "history", "relationship", "connection" -> "how_you_met"
            "relation", "role", "relationship role", "who is she to you" -> "relation"
            "call her", "address", "calls you", "what she calls you" -> "address"
            "also related to", "related to", "family", "siblings", "sisters", "kin" -> "related_to"
            "hard no", "hard-no", "boundaries", "limits", "avoid", "no-gos" -> "hard_no"
            "banned cliches", "banned clichés", "no cliches", "cliches" -> "banned_cliches"
            "narration", "pov", "point of view", "format" -> "narration"
            "cadence", "writing style", "tone cadence" -> "cadence"
            "about you", "you", "user", "user description", "mickey", "reader", "your role" -> "description"
            "scenario", "setup", "the setup", "scene", "opening", "premise", "situation", "plot", "story starter" -> "scenario"
            "age" -> "age"
            "country", "from", "nationality", "origin", "hometown", "heritage" -> "country"
            "height", "tall" -> "height"
            "build", "body", "body type", "figure", "physique", "measurements" -> "build"
            "hair", "hair color", "hairstyle", "hair style" -> "hair"
            "skin", "skin tone", "skin color", "complexion" -> "skin"
            "eyes", "eye color" -> "eyes"
            "clothes", "clothing", "wearing", "outfit", "attire", "wardrobe", "dressed in" -> "clothes"
            "walk", "gait", "walk / gait", "how she walks", "stride", "movement" -> "walk_gait"
            "posture", "resting posture", "stance" -> "posture"
            "hand habits", "hands", "gestures", "fidgets" -> "hand_habits"
            "eye contact", "eyes style", "gaze" -> "eye_contact"
            "breathing", "breathing tells", "voice tells", "voice pace" -> "breathing_tells"
            "entering", "entering beat", "entrance" -> "entering_beat"
            "touch style", "touch", "how she touches" -> "touch_style"
            "body tells", "arousal tells", "tension tells", "tells" -> "arousal_tells"
            "sitting", "sitting habits", "leaning" -> "sitting_habits"
            "footwear style", "heels", "shoes sound" -> "footwear_style"
            "hair physics", "hair style", "hair feel" -> "hair_physics"
            "marks", "distinguishing marks", "tattoos", "freckles", "scars" -> "distinctive_marks"
            "voice texture", "tone quality" -> "voice_texture"
            "outer", "outer layer", "jacket", "coat" -> "layer_outer"
            "top", "shirt", "blouse" -> "layer_top"
            "bottom", "skirt", "pants", "shorts" -> "layer_bottom"
            "under", "underwear", "lingerie" -> "layer_under"
            "footwear", "shoes" -> "layer_footwear"
            "makeup", "skin state", "perfume" -> "makeup_condition"
            "setting", "location", "where", "place", "environment" -> "setting"
            "kinks", "into", "turn-ons", "turn ons", "likes", "preferences", "interests", "fantasies" -> "kinks"
            "extras", "extra", "notes", "bio", "appearance", "details", "more", "background", "description", "about", "about her" -> "extras"
            "dynamic", "two dynamic", "chemistry" -> "dynamic"
            "second girl", "second", "girl 2", "2nd girl", "character 2", "companion 2" -> "section_second"
            "third girl", "third", "girl 3", "3rd girl", "character 3", "companion 3" -> "section_third"
            "looks", "appearance & looks", "scene & tastes", "who she is" -> "section_noop"
            else -> ""
        }
    }

    private fun assignField(draft: ParsedPersonaDraft, targetSlot: Int, key: String, value: String) {
        val v = value.trim()
        if (v.isEmpty()) return

        fun applyChar(ch: ParsedCharacterDraft) {
            when (key) {
                "age" -> ch.age = v
                "country" -> ch.country = v
                "height" -> ch.height = v
                "build" -> ch.build = v
                "hair" -> ch.hair = v
                "skin" -> ch.skin = v
                "eyes" -> ch.eyes = v
                "clothes" -> ch.clothes = v
                "setting" -> ch.setting = v
                "kinks" -> ch.kinks = appendLine(ch.kinks, v, ", ")
                "extras" -> ch.extras = appendLine(ch.extras, v, "\n")
                "walk_gait" -> ch.walkGait = v
                "posture" -> ch.posture = v
                "hand_habits" -> ch.handHabits = v
                "eye_contact" -> ch.eyeContact = v
                "breathing_tells" -> ch.breathingTells = v
                "entering_beat" -> ch.enteringBeat = v
                "touch_style" -> ch.touchStyle = v
                "arousal_tells" -> ch.arousalTells = v
                "sitting_habits" -> ch.sittingHabits = v
                "footwear_style" -> ch.footwearStyle = v
                "hair_physics" -> ch.hairPhysics = v
                "distinctive_marks" -> ch.distinctiveMarks = v
                "voice_texture" -> ch.voiceTexture = v
                "layer_outer" -> ch.layerOuter = v
                "layer_top" -> ch.layerTop = v
                "layer_bottom" -> ch.layerBottom = v
                "layer_under" -> ch.layerUnder = v
                "layer_footwear" -> ch.layerFootwear = v
                "makeup_condition" -> ch.makeupCondition = v
            }
        }

        val topOnlyKeys = setOf("scenario", "how_you_met", "hard_no", "banned_cliches", "folder", "narration", "cadence", "trait_weights", "relation", "address", "related_to")
        if (targetSlot == 2 && key !in topOnlyKeys) {
            val sec = draft.second ?: ParsedSecondaryDraft().also { draft.second = it }
            when (key) {
                "name" -> sec.name = v
                "preset" -> sec.preset = matchPresets(v)
                "dynamic" -> sec.dynamic = v.lowercase()
                "extras", "description", "verbal_tics" -> sec.description = appendLine(sec.description, v, "\n")
                else -> applyChar(sec.character)
            }
            return
        }
        if (targetSlot == 3 && key !in topOnlyKeys) {
            val th = draft.third ?: ParsedSecondaryDraft().also { draft.third = it }
            when (key) {
                "name" -> th.name = v
                "extras", "description" -> th.description = appendLine(th.description, v, "\n")
                else -> applyChar(th.character)
            }
            return
        }

        when (key) {
            "name" -> draft.name = v
            "relation" -> draft.relation = v
            "address" -> draft.address = v
            "related_to" -> draft.relatedTo = appendLine(draft.relatedTo, v, "; ")
            "folder" -> draft.folder = v
            "preset" -> draft.preset = matchPresets(v)
            "trait_weights" -> draft.traitWeights = v
            "verbal_tics" -> draft.verbalTics = appendLine(draft.verbalTics, v, "; ")
            "how_you_met" -> draft.howYouMet = appendLine(draft.howYouMet, v, "\n")
            "hard_no" -> draft.hardNo = appendLine(draft.hardNo, v, ", ")
            "banned_cliches" -> draft.bannedCliches = appendLine(draft.bannedCliches, v, ", ")
            "narration" -> {
                val l = v.lowercase()
                draft.narration = when {
                    l.contains("second") || l.contains("2nd") -> 1
                    l.contains("story") || l.contains("third") || l.contains("novel") -> 2
                    else -> 0
                }
            }
            "cadence" -> {
                val l = v.lowercase()
                draft.cadence = when {
                    l.contains("casual") || l.contains("text") -> "casual"
                    l.contains("cinematic") -> "cinematic"
                    l.contains("punch") || l.contains("direct") -> "punchy"
                    else -> ""
                }
            }
            "description" -> draft.description = appendLine(draft.description, v, "\n")
            "scenario" -> draft.scenario = appendLine(draft.scenario, v, "\n\n")
            else -> applyChar(draft.character)
        }
    }

    private fun appendLine(cur: String, add: String, sep: String): String =
        if (cur.isBlank()) add.trim() else cur.trimEnd() + sep + add.trim()

    private fun cleanBulletPrefix(rawLine: String): String =
        rawLine.trim().replace(Regex("^(?:[-*\\u2022\\u25aa\\u25e6\\u25cf]+|\\d+[.)])\\s*"), "").trim()

    fun parseSingleDraft(text: String): ParsedPersonaDraft? {
        val raw = text.trim()
        if (raw.isEmpty()) return null
        val draft = ParsedPersonaDraft()
        val labelRe = Regex("^\\s*([A-Za-z0-9][A-Za-z0-9 /&'_-]{1,34})(?:\\s*[:\\u2013\\u2014-]\\s*|\\t+)(.*)$")
        val bracketSectionRe = Regex("^\\s*\\[([A-Za-z0-9 _-]+)]\\s*$")

        var currentSlot = 1
        var activeMultilineKey: String? = null
        var pendingSingleValue = false
        val unmatchedProse = ArrayList<String>()
        var anyLabelFound = false

        for (rawLine in raw.lines()) {
            val trimmedRaw = rawLine.trim()
            val isBullet = trimmedRaw.matches(Regex("^(?:[-*\\u2022\\u25aa\\u25e6\\u25cf]+|\\d+[.)])\\s+.*"))
            val line = cleanBulletPrefix(rawLine)
            if (line.isEmpty()) {
                if (activeMultilineKey != "scenario") activeMultilineKey = null
                continue
            }

            val bm = bracketSectionRe.find(line)
            if (bm != null) {
                val ck = canonicalKey(bm.groupValues[1])
                pendingSingleValue = false
                if (ck == "section_second") { currentSlot = 2; activeMultilineKey = null; anyLabelFound = true; continue }
                if (ck == "section_third") { currentSlot = 3; activeMultilineKey = null; anyLabelFound = true; continue }
                if (ck == "section_noop") { activeMultilineKey = null; continue }
                if (ck.isNotEmpty()) { activeMultilineKey = ck; pendingSingleValue = true; anyLabelFound = true; continue }
            }

            val m = labelRe.find(line)
            if (m != null) {
                val rawLbl = m.groupValues[1].trim()
                val ck = canonicalKey(rawLbl)
                val valPart = m.groupValues[2].trim()
                if (ck == "section_second") {
                    currentSlot = 2; activeMultilineKey = null; pendingSingleValue = false; anyLabelFound = true
                    if (valPart.isNotEmpty()) assignField(draft, 2, "name", valPart)
                    continue
                }
                if (ck == "section_third") {
                    currentSlot = 3; activeMultilineKey = null; pendingSingleValue = false; anyLabelFound = true
                    if (valPart.isNotEmpty()) assignField(draft, 3, "name", valPart)
                    continue
                }
                if (ck == "section_noop") {
                    activeMultilineKey = null; pendingSingleValue = false
                    continue
                }
                if (ck.isNotEmpty()) {
                    anyLabelFound = true
                    if (valPart.isNotEmpty()) {
                        assignField(draft, currentSlot, ck, valPart)
                        pendingSingleValue = false
                        activeMultilineKey = if (ck == "scenario" || ck in setOf("extras", "kinks", "hard_no")) ck else null
                    } else {
                        pendingSingleValue = true
                        activeMultilineKey = ck
                    }
                    continue
                }
            }

            val contKey = activeMultilineKey
            val allowBulletList = isBullet && contKey in setOf("extras", "kinks", "hard_no")
            if (contKey != null && (pendingSingleValue || contKey == "scenario" || allowBulletList)) {
                assignField(draft, currentSlot, contKey, line)
                pendingSingleValue = false
            } else {
                activeMultilineKey = null
                unmatchedProse.add(line)
            }
        }

        // Prose fallback: extract structured cues from unmatched prose sentences into looks/bio, NOT scenario!
        if (unmatchedProse.isNotEmpty()) {
            val prose = unmatchedProse.joinToString("\n")
            if (draft.name.isEmpty()) {
                val firstLine = unmatchedProse.first()
                if (!anyLabelFound && firstLine.length in 2..36 && !firstLine.endsWith(".") && firstLine.split(" ").size <= 4) {
                    draft.name = firstLine
                }
            }
            if (draft.character.age.isEmpty()) {
                Regex("(?i)\\b(1[89]|[2-8]\\d)\\s*(?:years?\\s*old|y/?o)\\b").find(prose)?.let {
                    draft.character.age = it.groupValues[1]
                }
            }
            if (draft.character.country.isEmpty()) {
                Regex("\\b[fF]rom\\s+([A-Z][a-z]+(?:\\s+[A-Z][a-z]+)?)").find(prose)?.let {
                    draft.character.country = it.groupValues[1].trim()
                }
            }
            if (draft.character.height.isEmpty()) {
                Regex("(?i)\\b([4-6]['\\u2019]\\s*\\d{1,2}\"?|1\\d{2}\\s*cm)\\b").find(prose)?.let {
                    draft.character.height = it.groupValues[1].trim()
                }
            }
            if (draft.character.hair.isEmpty()) {
                Regex("(?i)(?:with|has|her)?\\s*([a-z-]+(?:\\s+[a-z-]+){0,2})\\s+hair\\b").find(prose)?.let { m ->
                    val rawHair = m.groupValues[1].trim().replace(Regex("(?i)^(?:with|and|has|her)\\s+"), "")
                    if (rawHair.isNotEmpty()) draft.character.hair = rawHair
                }
            }
            if (draft.character.eyes.isEmpty()) {
                Regex("(?i)\\b([a-z-]+(?:\\s+[a-z-]+)?)\\s+eyes\\b").find(prose)?.let { m ->
                    val rawEyes = m.groupValues[1].trim().replace(Regex("(?i)^(?:with|and|has|her)\\s+"), "")
                    if (rawEyes.isNotEmpty()) draft.character.eyes = rawEyes
                }
            }
            if (draft.character.skin.isEmpty()) {
                Regex("(?i)\\b([a-z-]+(?:\\s+[a-z-]+)?)\\s+(?:skin|complexion)\\b").find(prose)?.let { m ->
                    val rawSkin = m.groupValues[1].trim().replace(Regex("(?i)^(?:with|and|has|her)\\s+"), "")
                    if (rawSkin.isNotEmpty()) draft.character.skin = rawSkin
                }
            }
            if (draft.character.build.isEmpty()) {
                Regex("(?i)\\b(petite|curvy|athletic|slim|slender|thick|voluptuous|toned)\\b").find(prose)?.let {
                    draft.character.build = it.groupValues[1].lowercase()
                }
            }
            if (draft.character.clothes.isEmpty()) {
                Regex("(?i)\\b(?:wearing|dressed in)\\s+(?:a|an|some)?\\s*([^.;\\n]{3,70})").find(prose)?.let {
                    draft.character.clothes = it.groupValues[1].trim()
                }
            }
            if (draft.preset == "Flirty") {
                draft.preset = matchPresets(prose)
            }
            // Keep unmatched bio/notes in extras rather than polluting scenario!
            val leftovers = if (draft.name.isNotEmpty() && !anyLabelFound && unmatchedProse.first() == draft.name) {
                unmatchedProse.drop(1).joinToString("\n")
            } else prose
            if (leftovers.isNotBlank()) {
                draft.character.extras = appendLine(draft.character.extras, leftovers.take(800), "\n")
            }
        }

        if (draft.name.isEmpty()) draft.name = "Imported"
        return draft
    }

    fun toJson(d: ParsedPersonaDraft): JSONObject {
        fun charToJson(c: ParsedCharacterDraft): JSONObject = JSONObject()
            .put("age", c.age)
            .put("country", c.country)
            .put("height", c.height)
            .put("build", c.build)
            .put("hair", c.hair)
            .put("skin", c.skin)
            .put("eyes", c.eyes)
            .put("clothes", c.clothes)
            .put("setting", c.setting)
            .put("kinks", c.kinks)
            .put("extras", c.extras)
            .put("walk_gait", c.walkGait)
            .put("posture", c.posture)
            .put("hand_habits", c.handHabits)
            .put("eye_contact", c.eyeContact)
            .put("breathing_tells", c.breathingTells)
            .put("entering_beat", c.enteringBeat)
            .put("touch_style", c.touchStyle)
            .put("arousal_tells", c.arousalTells)
            .put("sitting_habits", c.sittingHabits)
            .put("footwear_style", c.footwearStyle)
            .put("hair_physics", c.hairPhysics)
            .put("distinctive_marks", c.distinctiveMarks)
            .put("voice_texture", c.voiceTexture)
            .put("layer_outer", c.layerOuter)
            .put("layer_top", c.layerTop)
            .put("layer_bottom", c.layerBottom)
            .put("layer_under", c.layerUnder)
            .put("layer_footwear", c.layerFootwear)
            .put("makeup_condition", c.makeupCondition)

        val out = JSONObject()
            .put("name", d.name)
            .put("folder", d.folder)
            .put("preset", d.preset)
            .put("trait_weights", d.traitWeights)
            .put("verbal_tics", d.verbalTics)
            .put("relation", d.relation)
            .put("address", d.address)
            .put("related_to", d.relatedTo)
            .put("how_you_met", d.howYouMet)
            .put("hard_no", d.hardNo)
            .put("banned_cliches", d.bannedCliches)
            .put("narration", d.narration)
            .put("cadence", d.cadence)
            .put("description", d.description)
            .put("scenario", d.scenario)
            .put("character", charToJson(d.character))

        d.second?.takeIf { it.name.isNotEmpty() || it.description.isNotEmpty() }?.let { sec ->
            out.put(
                "second",
                JSONObject()
                    .put("name", sec.name)
                    .put("preset", sec.preset.ifEmpty { "Flirty" })
                    .put("dynamic", sec.dynamic)
                    .put("description", sec.description)
                    .put("character", charToJson(sec.character))
            )
        }
        d.third?.takeIf { it.name.isNotEmpty() || it.description.isNotEmpty() }?.let { th ->
            out.put(
                "third",
                JSONObject()
                    .put("name", th.name)
                    .put("description", th.description)
                    .put("character", charToJson(th.character))
            )
        }
        return out
    }

    /**
     * Auto-parse any structured fields or prose look/setup cues sitting inside `draft.scenario`,
     * populating corresponding missing fields and stripping extracted `Label: value` lines
     * out of `scenario` while keeping genuine scenario sentences intact. Returns true if modified.
     */
    fun reconcileDraft(draft: ParsedPersonaDraft): Boolean {
        val rawScen = draft.scenario.trim()
        if (rawScen.isEmpty()) return false

        val labelRe = Regex("^\\s*([A-Za-z0-9][A-Za-z0-9 /&'_-]{1,34})(?:\\s*[:\\u2013\\u2014-]\\s*|\\t+)(.*)$")
        val bracketSectionRe = Regex("^\\s*\\[([A-Za-z0-9 _-]+)]\\s*$")
        val cleanScenarioLines = ArrayList<String>()
        var currentSlot = 1
        var activeNonScenMultiline: String? = null
        var pendingSingleValue = false
        var extractedAnyLabel = false

        fun fillIfBlank(target: Int, key: String, valPart: String) {
            if (target == 1) {
                when (key) {
                    "name" -> if (draft.name.isBlank() || draft.name == "Unnamed" || draft.name == "Imported") draft.name = valPart
                    "age" -> if (draft.character.age.isBlank()) draft.character.age = valPart
                    "country" -> if (draft.character.country.isBlank()) draft.character.country = valPart
                    "height" -> if (draft.character.height.isBlank()) draft.character.height = valPart
                    "build" -> if (draft.character.build.isBlank()) draft.character.build = valPart
                    "hair" -> if (draft.character.hair.isBlank()) draft.character.hair = valPart
                    "skin" -> if (draft.character.skin.isBlank()) draft.character.skin = valPart
                    "eyes" -> if (draft.character.eyes.isBlank()) draft.character.eyes = valPart
                    "clothes" -> if (draft.character.clothes.isBlank()) draft.character.clothes = valPart
                    "setting" -> if (draft.character.setting.isBlank()) draft.character.setting = valPart
                    "kinks" -> if (!draft.character.kinks.contains(valPart, true)) draft.character.kinks = appendLine(draft.character.kinks, valPart, ", ")
                    "extras" -> if (!draft.character.extras.contains(valPart, true)) draft.character.extras = appendLine(draft.character.extras, valPart, "\n")
                    "preset" -> if (draft.preset.isBlank() || draft.preset == "Flirty") draft.preset = matchPresets(valPart)
                    "trait_weights" -> if (draft.traitWeights.isBlank()) draft.traitWeights = valPart
                    "verbal_tics" -> if (!draft.verbalTics.contains(valPart, true)) draft.verbalTics = appendLine(draft.verbalTics, valPart, "; ")
                    "how_you_met" -> if (draft.howYouMet.isBlank()) draft.howYouMet = valPart else if (!draft.howYouMet.contains(valPart, true)) draft.howYouMet = appendLine(draft.howYouMet, valPart, "\n")
                    "hard_no" -> if (!draft.hardNo.contains(valPart, true)) draft.hardNo = appendLine(draft.hardNo, valPart, ", ")
                    "banned_cliches" -> if (!draft.bannedCliches.contains(valPart, true)) draft.bannedCliches = appendLine(draft.bannedCliches, valPart, ", ")
                    "folder" -> if (draft.folder.isBlank()) draft.folder = valPart
                    "description" -> if (draft.description.isBlank()) draft.description = valPart else if (!draft.description.contains(valPart, true)) draft.description = appendLine(draft.description, valPart, "\n")
                    "narration", "cadence" -> assignField(draft, 1, key, valPart)
                }
            } else {
                assignField(draft, target, key, valPart)
            }
        }

        for (rawLine in rawScen.lines()) {
            val trimmedRaw = rawLine.trim()
            val isBullet = trimmedRaw.matches(Regex("^(?:[-*\\u2022\\u25aa\\u25e6\\u25cf]+|\\d+[.)])\\s+.*"))
            val line = cleanBulletPrefix(rawLine)
            if (line.isEmpty()) {
                activeNonScenMultiline = null
                pendingSingleValue = false
                continue
            }

            val bm = bracketSectionRe.find(line)
            if (bm != null) {
                val ck = canonicalKey(bm.groupValues[1])
                pendingSingleValue = false
                if (ck == "section_second") { currentSlot = 2; activeNonScenMultiline = null; extractedAnyLabel = true; continue }
                if (ck == "section_third") { currentSlot = 3; activeNonScenMultiline = null; extractedAnyLabel = true; continue }
                if (ck == "section_noop") { activeNonScenMultiline = null; extractedAnyLabel = true; continue }
                if (ck == "scenario") { currentSlot = 1; activeNonScenMultiline = null; extractedAnyLabel = true; continue }
                if (ck.isNotEmpty()) { activeNonScenMultiline = ck; pendingSingleValue = true; extractedAnyLabel = true; continue }
            }

            val m = labelRe.find(line)
            if (m != null) {
                val ck = canonicalKey(m.groupValues[1].trim())
                val vp = m.groupValues[2].trim()
                if (ck == "section_second") {
                    currentSlot = 2; activeNonScenMultiline = null; pendingSingleValue = false; extractedAnyLabel = true
                    if (vp.isNotEmpty()) fillIfBlank(2, "name", vp)
                    continue
                }
                if (ck == "section_third") {
                    currentSlot = 3; activeNonScenMultiline = null; pendingSingleValue = false; extractedAnyLabel = true
                    if (vp.isNotEmpty()) fillIfBlank(3, "name", vp)
                    continue
                }
                if (ck == "section_noop") {
                    activeNonScenMultiline = null; pendingSingleValue = false; extractedAnyLabel = true
                    continue
                }
                if (ck == "scenario") {
                    currentSlot = 1; activeNonScenMultiline = null; pendingSingleValue = false; extractedAnyLabel = true
                    if (vp.isNotEmpty()) cleanScenarioLines.add(vp)
                    continue
                }
                if (ck.isNotEmpty()) {
                    extractedAnyLabel = true
                    val topOnlyKeys = setOf("how_you_met", "hard_no", "banned_cliches", "folder", "narration", "cadence", "trait_weights")
                    val slot = if (ck in topOnlyKeys) 1 else currentSlot
                    if (vp.isNotEmpty()) {
                        fillIfBlank(slot, ck, vp)
                        pendingSingleValue = false
                        activeNonScenMultiline = if (ck in setOf("extras", "kinks", "hard_no")) ck else null
                    } else {
                        pendingSingleValue = true
                        activeNonScenMultiline = ck
                    }
                    continue
                }
            }

            val contKey = activeNonScenMultiline
            val allowBulletList = isBullet && contKey in setOf("extras", "kinks", "hard_no")
            if (contKey != null && (pendingSingleValue || allowBulletList)) {
                fillIfBlank(currentSlot, contKey, line)
                pendingSingleValue = false
            } else {
                activeNonScenMultiline = null
                cleanScenarioLines.add(line)
            }
        }

        // Inspect remaining sentences/lines: move bio/looks cues into fields AND strip moved/duplicate bio lines from scenario!
        val keptAfterProse = ArrayList<String>()
        var backfilledFromProse = false
        val bioAgeRx = Regex("(?i)\\b(1[89]|[2-8]\\d)\\s*(?:years?\\s*old|y/?o)\\b")
        val bioCountryRx = Regex("\\b[fF]rom\\s+([A-Z][a-z]+(?:\\s+[A-Z][a-z]+)?)")
        val bioHeightRx = Regex("(?i)\\b([4-6]['\\u2019]\\s*\\d{1,2}\"?|1\\d{2}\\s*cm)\\b")
        val bioBuildRx = Regex("(?i)\\b(petite|curvy|athletic|slim|slender|thick|voluptuous|toned)\\b")
        val bioHairRx = Regex("(?i)(?:with|has|her)?\\s*([a-z-]+(?:\\s+[a-z-]+){0,2})\\s+hair\\b")
        val bioEyesRx = Regex("(?i)\\b([a-z-]+(?:\\s+[a-z-]+)?)\\s+eyes\\b")
        val bioSkinRx = Regex("(?i)\\b([a-z-]+(?:\\s+[a-z-]+)?)\\s+(?:skin|complexion)\\b")
        val bioClothesRx = Regex("(?i)\\b(?:wearing|dressed in)\\s+(?:a|an|some)?\\s*([^.;\\n]{3,70})")

        fun cleanMatch(m: MatchResult, stripPrefix: Boolean = false, lower: Boolean = false): String {
            var v = m.groupValues[1].trim()
            if (stripPrefix) v = v.replace(Regex("(?i)^(?:with|and|has|her)\\s+"), "").trim()
            if (lower) v = v.lowercase()
            return v
        }

        val knownValues = listOf(
            draft.name, draft.character.age, draft.character.country, draft.character.height,
            draft.character.build, draft.character.hair, draft.character.skin, draft.character.eyes,
            draft.character.clothes, draft.character.setting, draft.character.kinks, draft.character.extras,
            draft.verbalTics, draft.howYouMet, draft.hardNo, draft.description
        ).map { it.trim().lowercase() }.filter { it.length >= 3 }.toSet()

        for (block in cleanScenarioLines) {
            val sentences = block.split(Regex("(?<=[.!?])\\s+")).map { it.trim() }.filter { it.isNotEmpty() }
            val keptInBlock = ArrayList<String>()
            for (sent in sentences) {
                var hits = 0
                bioAgeRx.find(sent)?.let { hits++; if (draft.character.age.isBlank()) { draft.character.age = it.groupValues[1]; backfilledFromProse = true } }
                bioCountryRx.find(sent)?.let { hits++; val v = it.groupValues[1].trim(); if (draft.character.country.isBlank()) { draft.character.country = v; backfilledFromProse = true } }
                bioHeightRx.find(sent)?.let { hits++; val v = it.groupValues[1].trim(); if (draft.character.height.isBlank()) { draft.character.height = v; backfilledFromProse = true } }
                bioBuildRx.find(sent)?.let { hits++; val v = it.groupValues[1].lowercase(); if (draft.character.build.isBlank()) { draft.character.build = v; backfilledFromProse = true } }
                bioHairRx.find(sent)?.let { m -> val v = cleanMatch(m, stripPrefix = true); if (v.isNotEmpty()) { hits++; if (draft.character.hair.isBlank()) { draft.character.hair = v; backfilledFromProse = true } } }
                bioEyesRx.find(sent)?.let { m -> val v = cleanMatch(m, stripPrefix = true); if (v.isNotEmpty()) { hits++; if (draft.character.eyes.isBlank()) { draft.character.eyes = v; backfilledFromProse = true } } }
                bioSkinRx.find(sent)?.let { m -> val v = cleanMatch(m, stripPrefix = true); if (v.isNotEmpty()) { hits++; if (draft.character.skin.isBlank()) { draft.character.skin = v; backfilledFromProse = true } } }
                bioClothesRx.find(sent)?.let { m -> val v = m.groupValues[1].trim(); if (v.isNotEmpty()) { hits++; if (draft.character.clothes.isBlank()) { draft.character.clothes = v; backfilledFromProse = true } } }

                val lowSent = sent.lowercase().trimEnd('.', '!')
                val isExactDup = lowSent == draft.name.trim().lowercase() || knownValues.any { it == lowSent }
                val isStandaloneClothesOrBio = hits >= 1 && Regex("(?i)^(?:she\\s+is|she's|wearing|dressed\\s+in|[A-Z][a-z]+\\s+is\\s+\\d|\\d{2}\\s*(?:years?|y/?o))\\b").containsMatchIn(sent)
                val isMultiTraitBio = hits >= 2
                if (isExactDup || isStandaloneClothesOrBio || isMultiTraitBio) {
                    backfilledFromProse = true
                    continue // stripped from scenario so info isn't duplicated in two places!
                }
                keptInBlock.add(sent)
            }
            if (keptInBlock.isNotEmpty()) keptAfterProse.add(keptInBlock.joinToString(" "))
        }

        val finalScen = keptAfterProse.joinToString("\n").trim()
        val scenChanged = finalScen != rawScen
        if (scenChanged) draft.scenario = finalScen
        return extractedAnyLabel || backfilledFromProse || scenChanged
    }

    fun fromJson(p: JSONObject): ParsedPersonaDraft {
        fun charFromJson(c: JSONObject?): ParsedCharacterDraft = ParsedCharacterDraft(
            age = c?.optString("age", "").orEmpty(),
            country = c?.optString("country", "").orEmpty(),
            height = c?.optString("height", "").orEmpty(),
            build = c?.optString("build", "").orEmpty(),
            hair = c?.optString("hair", "").orEmpty(),
            skin = c?.optString("skin", "").orEmpty(),
            eyes = c?.optString("eyes", "").orEmpty(),
            clothes = c?.optString("clothes", "").orEmpty(),
            setting = c?.optString("setting", "").orEmpty(),
            kinks = c?.optString("kinks", "").orEmpty(),
            extras = c?.optString("extras", "").orEmpty(),
            walkGait = c?.optString("walk_gait", "").orEmpty(),
            posture = c?.optString("posture", "").orEmpty(),
            handHabits = c?.optString("hand_habits", "").orEmpty(),
            eyeContact = c?.optString("eye_contact", "").orEmpty(),
            breathingTells = c?.optString("breathing_tells", "").orEmpty(),
            enteringBeat = c?.optString("entering_beat", "").orEmpty(),
            touchStyle = c?.optString("touch_style", "").orEmpty(),
            arousalTells = c?.optString("arousal_tells", "").orEmpty(),
            sittingHabits = c?.optString("sitting_habits", "").orEmpty(),
            footwearStyle = c?.optString("footwear_style", "").orEmpty(),
            hairPhysics = c?.optString("hair_physics", "").orEmpty(),
            distinctiveMarks = c?.optString("distinctive_marks", "").orEmpty(),
            voiceTexture = c?.optString("voice_texture", "").orEmpty(),
            layerOuter = c?.optString("layer_outer", "").orEmpty(),
            layerTop = c?.optString("layer_top", "").orEmpty(),
            layerBottom = c?.optString("layer_bottom", "").orEmpty(),
            layerUnder = c?.optString("layer_under", "").orEmpty(),
            layerFootwear = c?.optString("layer_footwear", "").orEmpty(),
            makeupCondition = c?.optString("makeup_condition", "").orEmpty()
        )
        fun secFromJson(s: JSONObject?): ParsedSecondaryDraft? {
            if (s == null) return null
            return ParsedSecondaryDraft(
                name = s.optString("name", ""),
                preset = s.optString("preset", ""),
                dynamic = s.optString("dynamic", ""),
                description = s.optString("description", ""),
                character = charFromJson(s.optJSONObject("character"))
            )
        }
        return ParsedPersonaDraft(
            name = p.optString("name", ""),
            relation = p.optString("relation", ""),
            address = p.optString("address", ""),
            relatedTo = p.optString("related_to", ""),
            folder = p.optString("folder", ""),
            preset = p.optString("preset", "Flirty"),
            traitWeights = p.optString("trait_weights", ""),
            verbalTics = p.optString("verbal_tics", ""),
            howYouMet = p.optString("how_you_met", ""),
            hardNo = p.optString("hard_no", ""),
            bannedCliches = p.optString("banned_cliches", ""),
            narration = p.optInt("narration", 0),
            cadence = p.optString("cadence", ""),
            description = p.optString("description", ""),
            scenario = p.optString("scenario", ""),
            character = charFromJson(p.optJSONObject("character")),
            second = secFromJson(p.optJSONObject("second")),
            third = secFromJson(p.optJSONObject("third"))
        )
    }

    fun reconcilePersonaJson(p: JSONObject): Pair<JSONObject, Boolean> {
        val draft = fromJson(p)
        val changed = reconcileDraft(draft)
        if (!changed) return p to false
        val merged = JSONObject(p.toString())
        val parsed = toJson(draft)
        for (k in listOf("name", "relation", "address", "related_to", "folder", "preset", "trait_weights", "verbal_tics", "how_you_met", "hard_no", "banned_cliches", "narration", "cadence", "description", "scenario", "character")) {
            if (parsed.has(k)) merged.put(k, parsed.get(k))
        }
        // Preserve pics / picture on second & third while updating parsed fields
        if (parsed.has("second")) {
            val existingSec = merged.optJSONObject("second") ?: JSONObject()
            val newSec = parsed.getJSONObject("second")
            for (k in listOf("name", "preset", "dynamic", "description", "character")) existingSec.put(k, newSec.opt(k))
            merged.put("second", existingSec)
        }
        if (parsed.has("third")) {
            val existingTh = merged.optJSONObject("third") ?: JSONObject()
            val newTh = parsed.getJSONObject("third")
            for (k in listOf("name", "description", "character")) existingTh.put(k, newTh.opt(k))
            merged.put("third", existingTh)
        }
        return merged to true
    }

    fun parsePersonasJsonArray(text: String): JSONArray {
        val t = text.trim()
        if (t.isEmpty()) return JSONArray()
        try {
            if (t.startsWith("[")) return JSONArray(t)
        } catch (_: Exception) {}
        try {
            if (t.startsWith("{")) {
                val o = JSONObject(t)
                if (o.has("personas")) return o.getJSONArray("personas")
                return JSONArray().put(o)
            }
        } catch (_: Exception) {}

        // Split multi-persona docs delimited by explicit horizontal rule `---` or `===`
        val chunks = t.split(Regex("(?m)^\\s*[-=]{3,}\\s*$")).map { it.trim() }.filter { it.isNotEmpty() }
        val out = JSONArray()
        for (chunk in chunks) {
            parseSingleDraft(chunk)?.let { out.put(toJson(it)) }
        }
        return out
    }
}
