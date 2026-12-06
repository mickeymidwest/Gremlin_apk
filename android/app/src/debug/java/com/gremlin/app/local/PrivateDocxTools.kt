package com.gremlin.app.local

import android.app.AlertDialog
import android.content.Context
import android.graphics.Bitmap
import android.graphics.Color
import android.net.Uri
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import com.google.zxing.BarcodeFormat
import com.google.zxing.MultiFormatWriter
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.nio.charset.StandardCharsets
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

/**
 * .docx Persona Template & Exporter (#131, #132, #199) plus offline ZXing QR card generator (#133).
 */
object PrivateDocxTools {

    fun buildBlankTemplateLines(): List<String> = listOf(
        "GREMLIN PRIVATE PERSONA TEMPLATE (Fill in any lines you want, keep 18+)",
        "Name: ",
        "Age: 24",
        "Country: ",
        "Folder: ",
        "Height: ",
        "Build: ",
        "Hair: ",
        "Skin: ",
        "Eyes: ",
        "Clothes: ",
        "Setting: ",
        "Personality: Flirty, Playful",
        "Kinks: ",
        "Extras: ",
        "Sensory Anchor: ",
        "Triggers Warm: ",
        "Triggers Tease: ",
        "Secret Trait: ",
        "Style Card: none",
        "Dialogue Ratio: balanced",
        "Dialect Strength: normal",
        "Verbal Tics: ",
        "How You Met: ",
        "Hard No: ",
        "Banned Cliches: ",
        "Custom Rule: ",
        "About You: ",
        "Scenario: ",
        "",
        "[Second Girl]",
        "Name: ",
        "Age: 25",
        "Country: ",
        "Height: ",
        "Build: ",
        "Hair: ",
        "Skin: ",
        "Eyes: ",
        "Clothes: ",
        "Setting: ",
        "Personality: ",
        "Dynamic: ",
        "Kinks: ",
        "Extras: ",
        "",
        "[Third Girl]",
        "Name: ",
        "Age: 24",
        "Country: ",
        "Height: ",
        "Build: ",
        "Hair: ",
        "Skin: ",
        "Eyes: ",
        "Clothes: ",
        "Setting: ",
        "Personality: ",
        "Dynamic: ",
        "Kinks: ",
        "Extras: "
    )

    fun buildPersonaExportLines(p: JSONObject): List<String> {
        val out = ArrayList<String>()
        fun addIf(label: String, value: String) {
            val v = value.trim()
            if (v.isNotEmpty()) out.add("$label: $v")
        }
        val ch = p.optJSONObject("character") ?: JSONObject()
        addIf("Name", p.optString("name"))
        addIf("Folder", p.optString("folder"))
        addIf("Age", ch.optString("age"))
        addIf("Country", ch.optString("country"))
        addIf("Height", ch.optString("height"))
        addIf("Build", ch.optString("build"))
        addIf("Hair", ch.optString("hair"))
        addIf("Hair Physics", ch.optString("hair_physics"))
        addIf("Marks", ch.optString("distinctive_marks"))
        addIf("Skin", ch.optString("skin"))
        addIf("Eyes", ch.optString("eyes"))
        addIf("Voice Texture", ch.optString("voice_texture"))
        addIf("Clothes", ch.optString("clothes"))
        addIf("Outer", ch.optString("layer_outer"))
        addIf("Top", ch.optString("layer_top"))
        addIf("Bottom", ch.optString("layer_bottom"))
        addIf("Underwear", ch.optString("layer_under"))
        addIf("Footwear", ch.optString("layer_footwear"))
        addIf("Walk", ch.optString("walk_gait"))
        addIf("Posture", ch.optString("posture"))
        addIf("Hand Habits", ch.optString("hand_habits"))
        addIf("Eye Contact", ch.optString("eye_contact"))
        addIf("Body Tells", ch.optString("arousal_tells"))
        addIf("Entering", ch.optString("entering_beat"))
        addIf("Touch Style", ch.optString("touch_style"))
        addIf("Setting", ch.optString("setting"))
        addIf("Personality", p.optString("preset"))
        addIf("Kinks", ch.optString("kinks"))
        addIf("Extras", ch.optString("extras"))
        addIf("Verbal Tics", p.optString("verbal_tics"))
        addIf("How You Met", p.optString("how_you_met"))
        addIf("Hard No", p.optString("hard_no"))
        addIf("Banned Cliches", p.optString("banned_cliches"))
        addIf("About You", p.optString("description"))
        addIf("Scenario", p.optString("scenario"))

        fun appendCast(header: String, obj: JSONObject?) {
            if (obj == null) return
            val nm = obj.optString("name").trim()
            if (nm.isEmpty()) return
            out.add("")
            out.add(header)
            out.add("Name: $nm")
            val c = obj.optJSONObject("character") ?: JSONObject()
            addIf("Age", c.optString("age"))
            addIf("Country", c.optString("country"))
            addIf("Height", c.optString("height"))
            addIf("Build", c.optString("build"))
            addIf("Hair", c.optString("hair"))
            addIf("Skin", c.optString("skin"))
            addIf("Eyes", c.optString("eyes"))
            addIf("Clothes", c.optString("clothes"))
            addIf("Setting", c.optString("setting"))
            addIf("Personality", obj.optString("preset"))
            addIf("Dynamic", obj.optString("dynamic"))
            addIf("Kinks", c.optString("kinks"))
            addIf("Extras", c.optString("extras"))
        }
        appendCast("[Second Girl]", p.optJSONObject("second"))
        appendCast("[Third Girl]", p.optJSONObject("third"))
        return out
    }

    private fun xmlEscape(s: String): String = s
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\"", "&quot;")

    fun buildDocxBytes(lines: List<String>): ByteArray {
        val docXml = StringBuilder()
        docXml.append("""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>""")
        docXml.append("""<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>""")
        for (line in lines) {
            docXml.append("<w:p><w:r><w:t xml:space=\"preserve\">")
            docXml.append(xmlEscape(line))
            docXml.append("</w:t></w:r></w:p>")
        }
        docXml.append("</w:body></w:document>")

        val contentTypes = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>""" +
            """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">""" +
            """<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>""" +
            """<Default Extension="xml" ContentType="application/xml"/>""" +
            """<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>""" +
            """</Types>"""

        val rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>""" +
            """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">""" +
            """<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>""" +
            """</Relationships>"""

        val bos = ByteArrayOutputStream()
        ZipOutputStream(bos).use { zos ->
            fun put(name: String, body: String) {
                zos.putNextEntry(ZipEntry(name))
                zos.write(body.toByteArray(StandardCharsets.UTF_8))
                zos.closeEntry()
            }
            put("[Content_Types].xml", contentTypes)
            put("_rels/.rels", rels)
            put("word/document.xml", docXml.toString())
        }
        return bos.toByteArray()
    }

    fun writeDocxToUri(ctx: Context, uri: Uri, lines: List<String>): Boolean = try {
        val bytes = buildDocxBytes(lines)
        ctx.contentResolver.openOutputStream(uri)?.use { it.write(bytes) }
        true
    } catch (_: Exception) {
        false
    }

    fun buildQrPayload(p: JSONObject): String {
        val clean = JSONObject(p.toString())
        clean.remove("avatar")
        clean.remove("photos")
        clean.remove("avatar2")
        clean.remove("photos2")
        clean.remove("avatar3")
        clean.remove("photos3")
        return clean.toString()
    }

    fun showPersonaQrDialog(ctx: Context, p: JSONObject) {
        val payload = buildQrPayload(p)
        val size = (280 * ctx.resources.displayMetrics.density).toInt().coerceIn(360, 720)
        val bmp = try {
            val matrix = MultiFormatWriter().encode(payload, BarcodeFormat.QR_CODE, size, size)
            val pixels = IntArray(size * size)
            for (y in 0 until size) {
                val off = y * size
                for (x in 0 until size) {
                    pixels[off + x] = if (matrix.get(x, y)) Color.BLACK else Color.WHITE
                }
            }
            Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888).apply {
                setPixels(pixels, 0, size, 0, 0, size, size)
            }
        } catch (_: Exception) {
            null
        }
        val d = ctx.resources.displayMetrics.density
        val box = LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            val pad = (18 * d).toInt()
            setPadding(pad, pad, pad, pad)
        }
        if (bmp != null) {
            box.addView(ImageView(ctx).apply {
                setImageBitmap(bmp)
                adjustViewBounds = true
            })
        }
        box.addView(TextView(ctx).apply {
            text = "Offline QR card (text only, photos stripped). ${payload.length} chars."
            textSize = 12f
            setPadding(0, (8 * d).toInt(), 0, 0)
        })
        AlertDialog.Builder(ctx)
            .setTitle("QR Card: ${p.optString("name", "Persona")}")
            .setView(box)
            .setPositiveButton("Close", null)
            .show()
    }
}
