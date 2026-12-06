package com.gremlin.app.local

import android.app.AlertDialog
import android.app.Dialog
import android.widget.HorizontalScrollView
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.hardware.usb.UsbConstants
import android.hardware.usb.UsbDevice
import android.hardware.usb.UsbDeviceConnection
import android.hardware.usb.UsbEndpoint
import android.hardware.usb.UsbInterface
import android.hardware.usb.UsbManager
import android.graphics.Color
import android.graphics.Typeface
import android.os.Bundle
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.CheckBox
import android.widget.TextView
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import com.gremlin.app.R
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference

/** Zero-Day Lab (local build only, never committed). */
class DrillActivity : androidx.appcompat.app.AppCompatActivity() {
    private val bg = Color.parseColor("#06090D")
    private val card = Color.parseColor("#0D131A")
    private val green = Color.parseColor("#00F59B")
    private val amber = Color.parseColor("#FFB020")
    private val red = Color.parseColor("#FF3B5C")
    private val dim = Color.parseColor("#7E94A8")
    private val mono = Typeface.MONOSPACE

    private lateinit var conn: PrivateApiClient
    private lateinit var statusLine: TextView
    private lateinit var chainLine: TextView
    private lateinit var armedPill: TextView
    private lateinit var badges: TextView
    private lateinit var cmd: EditText
    private lateinit var console: TextView
    private lateinit var consoleScroll: ScrollView
    private var toolsDialog: Dialog? = null
    private var findingsSaved = 0
    private val streaming = AtomicBoolean(false)
    private val usbStreaming = AtomicBoolean(false)
    private val usbTarget = AtomicReference<UsbDevice?>(null)
    private lateinit var usbLine: TextView
    private lateinit var usbBadge: TextView
    private lateinit var usbStreamBtn: Button
    private var usbReceiver: BroadcastReceiver? = null
    private val PERM_ACTION = "com.gremlin.app.local.USB_PERMISSION"

    override fun onCreate(savedInstanceState: Bundle?) {
        Thread.setDefaultUncaughtExceptionHandler { _, e -> dumpCrash(e) }
        try {
            super.onCreate(savedInstanceState)
            buildUi()
            registerUsb()
            (intent?.getParcelableExtra(UsbManager.EXTRA_DEVICE) as? UsbDevice)?.let { onUsbDevice(it) }
        } catch (t: Throwable) {
            dumpCrash(t)
            setContentView(tv("ZERO-DAY LAB failed to start\n\n" + android.util.Log.getStackTraceString(t), 10f, red, false))
        }
    }

    override fun onDestroy() {
        usbReceiver?.let { runCatching { unregisterReceiver(it) } }
        usbReceiver = null
        super.onDestroy()
    }

    private fun usbManager() = getSystemService(Context.USB_SERVICE) as UsbManager

    private fun registerUsb() {
        val r = object : BroadcastReceiver() {
            override fun onReceive(ctx: Context, intent: Intent) {
                when (intent.action) {
                    UsbManager.ACTION_USB_DEVICE_ATTACHED ->
                        (intent.getParcelableExtra(UsbManager.EXTRA_DEVICE) as? UsbDevice)?.let {
                            log("+ usb attach ${"%04x".format(it.vendorId)}:${"%04x".format(it.productId)}", amber)
                            onUsbDevice(it)
                        }
                    UsbManager.ACTION_USB_DEVICE_DETACHED -> {
                        val gone = intent.getParcelableExtra(UsbManager.EXTRA_DEVICE) as? UsbDevice
                        if (gone != null && usbTarget.get()?.deviceId == gone.deviceId) {
                            usbTarget.set(null)
                            renderUsb(null)
                            log("- usb detached", dim)
                        }
                    }
                    PERM_ACTION -> {
                        val dev = intent.getParcelableExtra(UsbManager.EXTRA_DEVICE) as? UsbDevice
                        val granted = intent.getBooleanExtra(UsbManager.EXTRA_PERMISSION_GRANTED, false)
                        if (dev != null && granted) {
                            usbTarget.set(dev)
                            renderUsb(dev)
                            log("permission granted for ${dev.productName ?: "device"}", green)
                        } else {
                            log("! usb permission denied", red)
                        }
                    }
                }
            }
        }
        usbReceiver = r
        val filter = IntentFilter().apply {
            addAction(UsbManager.ACTION_USB_DEVICE_ATTACHED)
            addAction(UsbManager.ACTION_USB_DEVICE_DETACHED)
            addAction(PERM_ACTION)
        }
        runCatching { registerReceiver(r, filter, Context.RECEIVER_NOT_EXPORTED) }
        usbManager().deviceList.values.firstOrNull()?.let { onUsbDevice(it) }
    }

    private fun onUsbDevice(dev: UsbDevice) {
        val mgr = usbManager()
        if (mgr.hasPermission(dev)) {
            usbTarget.set(dev)
            renderUsb(dev)
        } else {
            val flags = PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_MUTABLE
            val pi = PendingIntent.getBroadcast(this, 0, Intent(PERM_ACTION).setPackage(packageName), flags)
            mgr.requestPermission(dev, pi)
            log("requesting usb permission for ${"%04x".format(dev.vendorId)}:${"%04x".format(dev.productId)}", amber)
        }
    }

    private fun usbBadgeFor(dev: UsbDevice): String {
        val classes = (0 until dev.interfaceCount).map { dev.getInterface(it).interfaceClass }
        return when {
            classes.any { it == UsbConstants.USB_CLASS_COMM } -> "UART-CDC"
            classes.any { it == UsbConstants.USB_CLASS_MASS_STORAGE } -> "STORAGE"
            classes.any { it == UsbConstants.USB_CLASS_HID } -> "HID"
            dev.vendorId == 0x0bda || dev.vendorId == 0x0b95 -> "ETHERNET"
            dev.vendorId == 0x18d1 || dev.vendorId == 0x04e8 || dev.vendorId == 0x22b8 -> "ADB"
            classes.any { it == 0xff } -> "VENDOR"
            else -> "OTHER"
        }
    }

    private fun usbKind(dev: UsbDevice): String = when (usbBadgeFor(dev)) {
        "UART-CDC", "VENDOR" -> "uart"
        "ETHERNET" -> "ethernet"
        "STORAGE" -> "storage"
        "ADB" -> "adb"
        else -> "unknown"
    }

    private fun renderUsb(dev: UsbDevice?) {
        refreshTelemetry()
        if (!::usbLine.isInitialized) return
        runOnUiThread {
            if (dev == null) {
                usbLine.text = "no OTG target — plug a device into the USB-C port"
                if (::usbBadge.isInitialized) usbBadge.text = "—"
                if (::usbStreamBtn.isInitialized) usbStreamBtn.isEnabled = false
            } else {
                usbLine.text = "%04x:%04x  %s".format(dev.vendorId, dev.productId, dev.productName ?: dev.manufacturerName ?: "usb device")
                if (::usbBadge.isInitialized) usbBadge.text = usbBadgeFor(dev)
                if (::usbStreamBtn.isInitialized) usbStreamBtn.isEnabled = true
            }
        }
    }

    private fun dumpCrash(t: Throwable) {
        try {
            val text = android.util.Log.getStackTraceString(t)
            val values = android.content.ContentValues().apply {
                put(android.provider.MediaStore.MediaColumns.DISPLAY_NAME, "zeroday_crash.txt")
                put(android.provider.MediaStore.MediaColumns.MIME_TYPE, "text/plain")
                put(android.provider.MediaStore.MediaColumns.RELATIVE_PATH, android.os.Environment.DIRECTORY_DOWNLOADS)
            }
            val uri = contentResolver.insert(android.provider.MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
            if (uri != null) contentResolver.openOutputStream(uri)?.use { it.write(text.toByteArray()) }
        } catch (_: Throwable) {}
    }

    private var armed = false
    private var vaultTarget: LinearLayout? = null

    private fun buildUi() {
        conn = PrivateApiClient(getSharedPreferences("magic_prefs", MODE_PRIVATE))
        window.statusBarColor = bg
        window.navigationBarColor = bg

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(bg)
        }
        ViewCompat.setOnApplyWindowInsetsListener(root) { v, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars())
            v.setPadding(bars.left, 0, bars.right, 0)
            insets
        }

        // ── top bar ─────────────────────────────────────────────────────────
        val topBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            setBackgroundColor(card)
            setPadding(dp(8), dp(6), dp(8), dp(6))
            gravity = Gravity.CENTER_VERTICAL
        }
        ViewCompat.setOnApplyWindowInsetsListener(topBar) { v, insets ->
            val top = insets.getInsets(WindowInsetsCompat.Type.statusBars()).top
            v.setPadding(dp(8), top + dp(6), dp(8), dp(6))
            insets
        }
        topBar.addView(toolCompact("[☰ TOOLS]") { showTools() })
        badges = tv("0", 9f, bg, true).apply {
            setBackgroundColor(amber)
            gravity = Gravity.CENTER
            setPadding(dp(5), dp(1), dp(5), dp(1))
        }
        topBar.addView(badges)
        statusLine = tv("SOCK:OFF  ADB:OFF  USB:OFF", 10f, dim, false).apply {
            setPadding(dp(8), 0, dp(8), 0)
            layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
        }
        topBar.addView(statusLine)
        armedPill = tv("SAFE", 10f, green, true).apply {
            setPadding(dp(10), dp(5), dp(10), dp(5))
            background = android.graphics.drawable.GradientDrawable().apply {
                cornerRadius = dp(999).toFloat(); setColor(card)
                setStroke(dp(1), green)
            }
            setOnClickListener { toggleArmed() }
        }
        topBar.addView(armedPill)
        root.addView(topBar)

        chainLine = tv("CHAIN: gemma4 → venice-coder", 9f, dim, false).apply {
            setPadding(dp(14), dp(2), dp(14), dp(2))
            setBackgroundColor(card)
        }
        root.addView(chainLine)

        // ── console (fills the screen) ──────────────────────────────────────
        console = tv("> ready — ☰ TOOLS for the deck, or type a command", 11f, dim, false).apply {
            typeface = mono
            setTextColor(dim)
        }
        consoleScroll = ScrollView(this).apply {
            setBackgroundColor(bg)
            setPadding(dp(12), dp(8), dp(12), dp(8))
            addView(console)
            layoutParams = LinearLayout.LayoutParams(-1, 0, 1f)
            isFillViewport = true
        }
        root.addView(consoleScroll)

        // ── quick keys ──────────────────────────────────────────────────────
        val keys = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            setPadding(dp(6), dp(6), dp(6), dp(2))
        }
        for ((label, action) in listOf<Pair<String, () -> Unit>>(
            "/" to { cmd.append("/") },
            "-" to { cmd.append("-") },
            "--" to { cmd.append("--") },
            "/override -30" to { cmd.setText("/override -30") },
            "VAULT" to { showTools(vaultOnly = true) },
            "CLEAR" to { console.text = ""; console.setTextColor(green) },
        )) {
            keys.addView(keycap(label, action))
        }
        root.addView(HorizontalScrollView(this).apply { isHorizontalScrollBarEnabled = false; addView(keys) })

        // ── command bar ─────────────────────────────────────────────────────
        val cmdRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            setBackgroundColor(card)
            setPadding(dp(10), dp(6), dp(10), dp(6))
            gravity = Gravity.CENTER_VERTICAL
        }
        ViewCompat.setOnApplyWindowInsetsListener(cmdRow) { v, insets ->
            val nav = insets.getInsets(WindowInsetsCompat.Type.navigationBars()).bottom
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime()).bottom
            v.setPadding(dp(10), dp(6), dp(10), maxOf(nav, ime) + dp(6))
            insets
        }
        cmd = EditText(this).apply {
            hint = "command / /override -30 / target note"
            setTextColor(green); setHintTextColor(dim); typeface = mono; textSize = 12f
            setBackgroundColor(Color.TRANSPARENT)
            layoutParams = LinearLayout.LayoutParams(0, -2, 1f)
        }
        cmdRow.addView(cmd)
        cmdRow.addView(toolCompact("SEND") {
            val text = cmd.text.toString().trim()
            if (text.isEmpty()) return@toolCompact
            cmd.setText("")
            sendCommand(text)
        })
        root.addView(cmdRow)

        setContentView(root)
        refreshTelemetry()
    }

    private fun keycap(label: String, action: () -> Unit) =
        tv(label, 10f, dim, false).apply {
            setPadding(dp(8), dp(4), dp(8), dp(4))
            setOnClickListener { action() }
        }

    private fun setArmedUi(isArmed: Boolean) {
        armed = isArmed
        armedPill.text = if (armed) "ARMED" else "SAFE"
        val c = if (armed) red else green
        armedPill.setTextColor(c)
        (armedPill.background as? android.graphics.drawable.GradientDrawable)?.setStroke(dp(1), c)
    }

    private fun toggleArmed() {
        val next = !armed
        setArmedUi(next)
        log(if (next) "! interlock armed — probes are live" else "safe recon — read only", if (next) amber else dim)
        Thread {
            if (next) {
                call("/zeroday/start", "POST", JSONObject().put("minutes", 30).put("target", "this network"))
            } else {
                call("/zeroday/stop", "POST", JSONObject())
            }
        }.start()
    }

    private fun act(label: String, block: () -> Unit) {
        toolsDialog?.dismiss()
        promptLine(label)
        block()
    }

    private fun promptLine(cmdText: String) {
        log("zeroday@lab:~$ $cmdText", green)
    }

    // ── tools drawer ────────────────────────────────────────────────────────
    private fun toolBtn(label: String, action: () -> Unit) =
        Button(this).apply {
            text = label
            isAllCaps = false
            textSize = 10f
            typeface = mono
            setTextColor(green)
            setBackgroundColor(Color.parseColor("#131B24"))
            minWidth = 0; minimumWidth = 0
            setPadding(dp(8), dp(4), dp(8), dp(4))
            layoutParams = LinearLayout.LayoutParams(0, -2, 1f).apply { setMargins(dp(2), dp(2), dp(2), dp(2)) }
            setOnClickListener { action() }
        }

    private fun toolRow(vararg btns: Pair<String, () -> Unit>): LinearLayout {
        val row = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        for ((l, a) in btns) row.addView(toolBtn(l, a))
        return row
    }

    private fun drawerSection(box: LinearLayout, title: String) {
        box.addView(tv(title, 10f, amber, true).apply { setPadding(dp(2), dp(12), dp(2), dp(4)) })
    }

    private fun showTools(vaultOnly: Boolean = false) {
        val d = Dialog(this, android.R.style.Theme_DeviceDefault_Dialog_NoActionBar)
        d.setOnDismissListener { toolsDialog = null }
        val scroll = ScrollView(this)
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(bg)
            setPadding(dp(14), dp(10), dp(14), dp(24))
        }
        val headRow = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
        headRow.addView(tv("☰ TOOLS", 14f, green, true), LinearLayout.LayoutParams(0, -2, 1f))
        headRow.addView(toolBtn("CLOSE") { d.dismiss() }.apply { layoutParams = LinearLayout.LayoutParams(-2, -2) })
        box.addView(headRow)

        if (!vaultOnly) {
            drawerSection(box, "USB OTG FIELD DECK")
            usbLine = tv("no OTG target — plug a device into the USB-C port", 10f, dim, false)
            box.addView(usbLine)
            box.addView(toolRow(
                "STREAM TO LAB" to { act("field-stream ${usbTarget.get()?.let { "%04x:%04x".format(it.vendorId, it.productId) } ?: "-"}") { streamUsb() } },
                "AUDIT APPS" to { act("device-inventory") { auditApps(this) } },
            ).apply { renderUsb(usbTarget.get()) })

            drawerSection(box, "AUDIT & HIVE")
            box.addView(toolRow(
                "ADB SURFACE" to { act("scan") { stream("/zeroday/scan?full=1") } },
                "BASELINE DIFF" to { act("scan --baseline") { stream("/zeroday/scan") } },
            ))
            box.addView(toolRow(
                "APK PULL" to { act("apk-pull") { promptPackage() } },
                "IPC FUZZER" to { act("ipc-fuzz") { fuzzIpc() } },
            ))
            box.addView(toolRow(
                "REPO AUDIT (HIVE)" to { act("repo-audit") { promptRepo() } },
                "EXPORT" to { act("export") { runJson("/zeroday/lab/export", null, "GET") } },
            ))
            box.addView(toolRow(
                "NET SCAN" to { act("net-scan") { stream("/zeroday/net/scan") } },
                "NET SNIFF" to { act("net-sniff 15s") { stream("/zeroday/net/sniff?seconds=15") } },
                "TAKE OVER" to { act("takeover") {
                    if (!armed) { log("! arm first", amber); return@act }
                    streamPost("/zeroday/net/takeover", JSONObject().put("armed", true))
                } },
            ))

            drawerSection(box, "PIXEL · ADB")
            box.addView(toolRow(
                "DEVICE INFO" to { act("adb-info") { stream("/zeroday/lab/adb/info") } },
                "PACKAGES" to { act("adb-packages") { prompt("Package filter", "blank = all third-party") { f -> stream("/zeroday/lab/adb/packages?filter=" + enc(f)) } } },
                "LOGCAT" to { act("adb-logcat") { prompt("Logcat grep", "blank = everything, 10s") { f -> stream("/zeroday/lab/adb/logcat?seconds=10&filter=" + enc(f)) } } },
            ))
            box.addView(toolRow(
                "SHELL" to { act("adb-shell") { prompt("adb shell", "id; getprop; ls /sdcard") { c -> streamPost("/zeroday/lab/adb/shell", JSONObject().put("cmd", c)) } } },
                "APP FLAGS" to { act("app-flags") { prompt("Package", "com.example.app") { p -> streamPost("/zeroday/lab/adb/flags", JSONObject().put("package", p)) } } },
                "FORWARDS" to { act("adb-forwards") { stream("/zeroday/lab/adb/ports") } },
                "SHOT" to { act("screenshot") { stream("/zeroday/lab/adb/screenshot") } },
            ))

            drawerSection(box, "NETWORK")
            box.addView(toolRow(
                "HOSTS" to { act("net-hosts") { stream("/zeroday/lab/net/hosts") } },
                "PORT SCAN" to { act("port-scan") { prompt("Target", "192.168.1.1 or hostname") { t -> stream("/zeroday/lab/net/ports?target=" + enc(t)) } } },
                "FULL" to { act("port-scan --full") { prompt("Target", "1-65535, slow") { t -> stream("/zeroday/lab/net/ports?full=1&target=" + enc(t)) } } },
            ))
            box.addView(toolRow(
                "BANNER" to { act("banner") { promptHostPort("Service banner") { h, pt -> stream("/zeroday/lab/net/banner?host=" + enc(h) + "&port=" + pt) } } },
                "DNS" to { act("dns") { prompt("Name", "example.com") { n -> stream("/zeroday/lab/net/dns?name=" + enc(n)) } } },
                "TLS" to { act("tls") { promptHostPort("TLS inspect") { h, pt -> stream("/zeroday/lab/net/tls?host=" + enc(h) + "&port=" + pt) } } },
            ))
            box.addView(toolRow(
                "HTTP HEAD" to { act("http-head") { prompt("URL", "https://host/") { u -> stream("/zeroday/lab/net/http?url=" + enc(u)) } } },
                "DIR PROBE" to { act("dir-probe") { prompt("Base URL", "https://host") { u -> stream("/zeroday/lab/net/dirs?url=" + enc(u)) } } },
            ))

            drawerSection(box, "UTIL")
            box.addView(toolRow(
                "SHA256" to { act("sha256") { prompt("Text to hash", "") { t -> runJson("/zeroday/lab/crypto", JSONObject().put("op", "sha256").put("text", t)) } } },
                "BASE64" to { act("base64") { prompt("Encode / decode (-d: prefix)", "") { t ->
                    if (t.startsWith("-d:")) runJson("/zeroday/lab/crypto", JSONObject().put("op", "unb64").put("text", t.removePrefix("-d:")))
                    else runJson("/zeroday/lab/crypto", JSONObject().put("op", "b64").put("text", t))
                } } },
                "HEX" to { act("hex") { prompt("Text to hex", "") { t -> runJson("/zeroday/lab/crypto", JSONObject().put("op", "hex").put("text", t)) } } },
            ))
            box.addView(toolRow(
                "JWT DECODE" to { act("jwt") { prompt("Token", "eyJ…") { t -> runJson("/zeroday/lab/jwt", JSONObject().put("token", t)) } } },
            ))
        }

        drawerSection(box, "FINDINGS VAULT")
        val vault = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        val vaultHead = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        vaultHead.addView(tv("saved reproductions", 9f, dim, false), LinearLayout.LayoutParams(0, -2, 1f))
        vaultHead.addView(toolBtn("REFRESH FINDINGS") { renderFindings(vault) }.apply { layoutParams = LinearLayout.LayoutParams(-2, -2) })
        box.addView(vaultHead)
        box.addView(vault)
        renderFindings(vault)

        scroll.addView(box)
        d.setContentView(scroll)
        d.window?.let { w ->
            w.setBackgroundDrawable(android.graphics.drawable.ColorDrawable(bg))
            w.setLayout(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.MATCH_PARENT)
            w.setGravity(Gravity.BOTTOM)
            w.setDimAmount(0.25f)
            w.addFlags(android.view.WindowManager.LayoutParams.FLAG_DIM_BEHIND)
            ViewCompat.setOnApplyWindowInsetsListener(w.decorView) { v, insets ->
                val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars())
                v.setPadding(0, bars.top, 0, bars.bottom)
                insets
            }
        }
        toolsDialog = d
        d.show()
    }


    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()

    private fun tv(text: String, size: Float, color: Int, bold: Boolean) =
        TextView(this).apply {
            this.text = text
            textSize = size
            setTextColor(color)
            typeface = if (bold) Typeface.create(mono, Typeface.BOLD) else mono
        }

    private fun cardBox(accent: Int) = LinearLayout(this).apply {
        orientation = LinearLayout.VERTICAL
        setBackgroundColor(card)
        setPadding(18, 14, 18, 14)
        layoutParams = LinearLayout.LayoutParams(-1, -2).apply { bottomMargin = 12 }
        setOnClickListener { }
    }

    private fun section(title: String) =
        tv(title, 11f, dim, true).apply { setPadding(0, 12, 0, 4) }

    private fun deck(vararg btns: Pair<String, () -> Unit>): LinearLayout {
        val row = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        for ((label, action) in btns) row.addView(tool(label, action))
        return row
    }

    private fun pill(text: String) =
        tv(text, 10f, dim, false).apply {
            background = android.graphics.drawable.GradientDrawable().apply {
                cornerRadius = dp(999).toFloat()
                setColor(card)
                setStroke(dp(1), Color.parseColor("#22303C"))
            }
            setPadding(dp(9), dp(4), dp(9), dp(4))
            layoutParams = LinearLayout.LayoutParams(-2, -2).apply { rightMargin = dp(6) }
        }

    private fun pane() =
        LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            background = android.graphics.drawable.GradientDrawable().apply {
                cornerRadius = dp(10).toFloat()
                setColor(card)
                setStroke(dp(1), Color.parseColor("#22303C"))
            }
            setPadding(dp(12), dp(10), dp(12), dp(10))
            layoutParams = LinearLayout.LayoutParams(-1, -2).apply { bottomMargin = dp(10) }
        }

    private fun toolCompact(label: String, action: () -> Unit) =
        Button(this).apply {
            text = label
            isAllCaps = false
            textSize = 10f
            typeface = mono
            setTextColor(green)
            setBackgroundColor(Color.parseColor("#131B24"))
            minWidth = 0
            minimumWidth = 0
            setPadding(dp(10), dp(4), dp(10), dp(4))
            layoutParams = LinearLayout.LayoutParams(-2, -2).apply { leftMargin = dp(8) }
            setOnClickListener { action() }
        }

    private fun tool(label: String, action: () -> Unit) =
        Button(this).apply {
            text = label
            isAllCaps = false
            textSize = 11f
            typeface = mono
            setTextColor(green)
            setBackgroundColor(card)
            layoutParams = LinearLayout.LayoutParams(0, -2, 1f).apply { setMargins(0, 4, 6, 4) }
            setOnClickListener { action() }
        }

    private fun log(line: String, color: Int = green) {
        val append = {
            if (console.text.startsWith("> ready")) { console.text = ""; console.setTextColor(green) }
            console.append(if (console.text.isEmpty()) line else "\n$line")
            consoleScroll.post { consoleScroll.fullScroll(View.FOCUS_DOWN) }
            Unit
        }
        if (android.os.Looper.myLooper() == android.os.Looper.getMainLooper()) append() else runOnUiThread(append)
    }

    private fun call(path: String, method: String, body: JSONObject? = null): JSONObject? =
        try {
            val url = URL(conn.serverUrl() + path)
            (url.openConnection() as HttpURLConnection).apply {
                requestMethod = method
                setRequestProperty("Authorization", "Bearer " + conn.serverToken())
                connectTimeout = 8000
                readTimeout = 20000
                if (body != null) {
                    setRequestProperty("Content-Type", "application/json")
                    doOutput = true
                    outputStream.use { it.write(body.toString().toByteArray()) }
                }
                val stream = if (responseCode in 200..299) inputStream else errorStream
                val text = stream?.bufferedReader()?.readText().orEmpty()
                JSONObject(if (text.isBlank()) "{}" else text)
            }
        } catch (e: Exception) { JSONObject().put("error", e.message ?: "unreachable") } as JSONObject

    private fun refreshTelemetry() {
        Thread {
            val r = call("/zeroday/status", "GET")
            runOnUiThread {
                val ok = r?.optBoolean("ok") == true
                val adb = r?.optBoolean("adb") == true
                val usb = usbTarget.get() != null
                if (!::statusLine.isInitialized) return@runOnUiThread
                statusLine.text = "SOCK:${if (ok) "ON" else "OFF"}  ADB:${if (adb) "ON" else "OFF"}  USB:${if (usb) "ON" else "OFF"}"
                statusLine.setTextColor(if (ok && adb) dim else amber)
                findingsSaved = r?.optInt("findings", 0) ?: 0
                if (::badges.isInitialized) {
                    badges.text = findingsSaved.toString()
                    badges.visibility = if (findingsSaved > 0) View.VISIBLE else View.GONE
                }
            }
        }.start()
    }

    private fun runScan(baseline: Boolean) {
        val path = if (baseline) "/zeroday/scan" else "/zeroday/scan?full=1"
        log("> ${if (baseline) "baseline diff" else "full surface scan"}")
        stream(path)
    }

    private fun promptPackage() {
        val et = EditText(this).apply { hint = "com.example.app"; inputType = InputType.TYPE_CLASS_TEXT }
        AlertDialog.Builder(this).setTitle("APK pull & inspect").setView(et)
            .setPositiveButton("Pull") { _, _ ->
                val pkg = et.text.toString().trim()
                if (pkg.isEmpty()) return@setPositiveButton
                log("> apk pull $pkg")
                Thread {
                    val r = call("/zeroday/apk-pull", "POST", JSONObject().put("package", pkg))
                    runOnUiThread { log(r?.optString("error") ?: "apk findings: ${r?.optJSONArray("findings")?.length() ?: 0}", if (r?.has("error") == true) red else green); loadFindings() }
                }.start()
            }.setNegativeButton("Cancel", null).show()
    }

    private fun fuzzIpc() {
        if (!armed) { log("! arm first", amber); return }
        log("> ipc fuzz (armed)")
        Thread {
            val r = call("/zeroday/ipc-fuzz", "POST", JSONObject().put("armed", true))
            runOnUiThread {
                log(r?.optString("error") ?: "confirmed: ${r?.optJSONArray("confirmed")?.length() ?: 0}", if (r?.has("error") == true) red else green)
                loadFindings()
            }
        }.start()
    }

    private fun promptRepo() {
        val et = EditText(this).apply { hint = "/path/to/repo"; inputType = InputType.TYPE_CLASS_TEXT }
        AlertDialog.Builder(this).setTitle("Repo audit via Hive").setView(et)
            .setPositiveButton("Queue") { _, _ ->
                val path = et.text.toString().trim()
                val spec = "Audit $path for exploitable bugs, write a failing PoC/verifier test, fix and verify."
                log("> hive audit: $path")
                streamPost("/zeroday/build", JSONObject().put("spec", spec))
            }.setNegativeButton("Cancel", null).show()
    }

    private fun stream(path: String) = stream(path, "GET", null)

    private fun streamPost(path: String, body: JSONObject) = stream(path, "POST", body)

    private fun stream(path: String, method: String, body: JSONObject?) {
        if (!streaming.compareAndSet(false, true)) return
        Thread {
            try {
                val url = URL(conn.serverUrl() + path)
                val c = (url.openConnection() as HttpURLConnection).apply {
                    requestMethod = method
                    setRequestProperty("Authorization", "Bearer " + conn.serverToken())
                    setRequestProperty("Accept", "text/event-stream")
                    readTimeout = 120000
                    if (body != null) {
                        setRequestProperty("Content-Type", "application/json")
                        doOutput = true
                        outputStream.use { it.write(body.toString().toByteArray()) }
                    }
                }
                BufferedReader(InputStreamReader(c.inputStream)).use { br ->
                    var event = ""
                    while (true) {
                        val line = br.readLine() ?: break
                        when {
                            line.startsWith("event: ") -> event = line.removePrefix("event: ")
                            line.startsWith("data: ") -> {
                                val v = JSONObject(line.removePrefix("data: "))
                                when (event) {
                                    "finding" -> log("· ${v.optString("title")} ${v.optString("detail")}", when (v.optString("severity")) { "high" -> red; "medium" -> amber; else -> dim })
                                    "confirmed" -> { log("CONFIRMED ${v.optString("title")}", red) }
                                    "target" -> log("▲ ${v.optString("product")} ${"%04x:%04x".format(v.optInt("vid"), v.optInt("pid"))} [${v.optString("kind")}]", amber)
                                    "fingerprint" -> log("· ${v.optString("label")} ${v.optString("detail")}", when (v.optString("severity")) { "high" -> red; "medium" -> amber; else -> dim })
                                    "line" -> log(v.optString("title"), dim)
                                    "thought" -> log("· ${v.optString("text")}", dim)
                                    "activity" -> if (v.optString("stage") == "TOOL") log("→ ${v.optString("detail")}", amber)
                                    "tool_call" -> log("⏵ ${v.optString("name")} ${v.optString("arguments")}", amber)
                                    "tool_result" -> log(if (v.optBoolean("ok")) "⏴ ${v.optString("output").take(800)}" else "✗ ${v.optString("output").take(800)}", if (v.optBoolean("ok")) dim else red)
                                    "delta" -> {
                                        val chunk = v.optString("text")
                                        runOnUiThread {
                                            if (console.text.startsWith("> ready")) { console.text = ""; console.setTextColor(green) }
                                            console.append(chunk)
                                            consoleScroll.post { consoleScroll.fullScroll(View.FOCUS_DOWN) }
                                        }
                                    }
                                    "stage", "status" -> log("· ${v.optString("stage")} ${v.optString("detail").ifEmpty { v.optString("message") }}", dim)
                                    "error" -> log("! ${v.optString("error").ifEmpty { v.optString("message") }}", red)
                                    "done" -> log("— done —", dim)
                                }
                            }
                        }
                    }
                }
            } catch (e: Exception) { log("! ${e.message}", red) }
            runOnUiThread { streaming.set(false); refreshTelemetry(); loadFindings() }
        }.start()
    }

    private fun sendCommand(text: String) {
        when {
            text == "/clear" -> {
                console.text = ""; console.setTextColor(green)
                Thread { call("/zeroday/chat/clear", "POST", JSONObject()) }.start()
                return
            }
            text == "/help" -> {
                promptLine(text)
                log("tools: ☰ TOOLS   interlock: /override -30   clear: /clear", dim)
                log("anything else is spoken to the agent, which can run the tools itself", dim)
                return
            }
        }
        if (!text.startsWith("/override")) {
            promptLine(text)
            streamPost("/zeroday/chat", JSONObject().put("message", text))
            return
        }
        promptLine(text)
        if (text.startsWith("/override")) {
            val mins = Regex("-?(\\d+)").find(text)?.groupValues?.get(1)?.toIntOrNull() ?: 30
            Thread {
                val r = call("/zeroday/start", "POST", JSONObject().put("minutes", mins).put("target", "this network"))
                runOnUiThread {
                    if (r?.optBoolean("active") == true) setArmedUi(true)
                    log(r?.optString("intro") ?: r?.optString("error") ?: "armed", green)
                }
            }.start()
            return
        }
        Thread {
            val r = call("/zeroday/chat", "POST", JSONObject().put("message", text))
            runOnUiThread { log(r?.optString("answer") ?: r?.optString("error") ?: "…", green) }
        }.start()
    }

    private fun enc(v: String) = android.net.Uri.encode(v)

    private fun prompt(title: String, hint: String, onOk: (String) -> Unit) {
        val et = EditText(this).apply {
            this.hint = hint
            inputType = InputType.TYPE_CLASS_TEXT
            setTextColor(green); typeface = mono
        }
        AlertDialog.Builder(this).setTitle(title).setView(et)
            .setPositiveButton("Run") { _, _ -> onOk(et.text.toString().trim()) }
            .setNegativeButton("Cancel", null).show()
    }

    private fun promptHostPort(title: String, onOk: (String, String) -> Unit) {
        val box = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        val host = EditText(this).apply { hint = "host / ip"; setTextColor(green); typeface = mono }
        val port = EditText(this).apply {
            hint = "port"; setTextColor(green); typeface = mono
            inputType = InputType.TYPE_CLASS_NUMBER
        }
        box.addView(host); box.addView(port)
        AlertDialog.Builder(this).setTitle(title).setView(box)
            .setPositiveButton("Run") { _, _ ->
                val h = host.text.toString().trim()
                val pt = port.text.toString().trim().ifEmpty { "80" }
                if (h.isNotEmpty()) onOk(h, pt)
            }
            .setNegativeButton("Cancel", null).show()
    }

    private fun runJson(path: String, body: JSONObject?, method: String = "POST") {
        Thread {
            val r = call(path, method, body)
            val pretty = r?.toString(2) ?: "{}"
            runOnUiThread {
                log(pretty.take(2000), if (r?.optBoolean("ok") == false) red else green)
            }
        }.start()
    }

    private fun usbDescriptor(dev: UsbDevice, payload: String): JSONObject {
        val ifaces = org.json.JSONArray()
        for (i in 0 until dev.interfaceCount) {
            val f = dev.getInterface(i)
            ifaces.put(JSONObject().put("class", f.interfaceClass).put("subclass", f.interfaceSubclass).put("protocol", f.interfaceProtocol))
        }
        return JSONObject()
            .put("vid", dev.vendorId).put("pid", dev.productId)
            .put("product", dev.productName ?: "").put("manufacturer", dev.manufacturerName ?: "")
            .put("serial", runCatching { dev.serialNumber }.getOrDefault(""))
            .put("kind", usbKind(dev)).put("interfaces", ifaces).put("payload", payload)
    }

    /** Best-effort byte capture: claim the first bulk-IN interface and read for a
     *  few seconds. CDC devices get a 115200 8N1 line-coding first. */
    private fun readUsb(dev: UsbDevice, seconds: Int = 4): String {
        val mgr = usbManager()
        val conn: UsbDeviceConnection = mgr.openDevice(dev) ?: return ""
        val sb = StringBuilder()
        try {
            for (i in 0 until dev.interfaceCount) {
                val f: UsbInterface = dev.getInterface(i)
                var ep: UsbEndpoint? = null
                for (e in 0 until f.endpointCount) {
                    val cand = f.getEndpoint(e)
                    if (cand.direction == UsbConstants.USB_DIR_IN && cand.type == UsbConstants.USB_ENDPOINT_XFER_BULK) { ep = cand; break }
                }
                if (ep == null) continue
                if (!conn.claimInterface(f, true)) continue
                if (f.interfaceClass == UsbConstants.USB_CLASS_COMM) {
                    val line = byteArrayOf(0x00, 0xC2.toByte(), 0x01, 0x00, 0x00, 0x00, 0x08)
                    conn.controlTransfer(0x21, 0x20, 0, i, line, line.size, 500)
                }
                val buf = ByteArray(4096)
                val deadline = System.currentTimeMillis() + seconds * 1000L
                while (System.currentTimeMillis() < deadline && sb.length < 16000) {
                    val n = conn.bulkTransfer(ep, buf, buf.size, 600)
                    if (n > 0) sb.append(String(buf, 0, n, Charsets.ISO_8859_1))
                }
                conn.releaseInterface(f)
                if (sb.isNotEmpty()) break
            }
        } catch (_: Throwable) {
        } finally {
            runCatching { conn.close() }
        }
        return sb.toString().filter { it == '\n' || it == '\r' || it == '\t' || (it.code in 32..126) }
    }

    private fun lanProbe(): String {
        val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as android.net.ConnectivityManager
        val nets = cm.allNetworks
        for (n in nets) {
            val lp = cm.getLinkProperties(n) ?: continue
            if (lp.interfaceName?.startsWith("usb") != true && lp.interfaceName?.startsWith("eth") != true) continue
            val la = lp.linkAddresses.firstOrNull() ?: continue
            val addr = la.address
            val host = addr.hostAddress ?: continue
            if (host.contains(':') || la.prefixLength < 20) continue
            val prefix = host.substringBeforeLast('.')
            val sb = StringBuilder("## wired probe $prefix.0/24\n")
            for (i in 1..254) {
                val h = "$prefix.$i"
                for (port in intArrayOf(22, 23, 80, 443, 8080, 5555)) {
                    val open = runCatching {
                        java.net.Socket().use { it.connect(java.net.InetSocketAddress(h, port), 120); true }
                    }.getOrDefault(false)
                    if (open) sb.append("$h:$port open\n")
                }
            }
            return sb.toString()
        }
        return ""
    }

    private fun streamUsb() {
        val dev = usbTarget.get()
        if (dev == null) { log("! no OTG target", amber); return }
        if (!usbStreaming.compareAndSet(false, true)) return
        log("> capture + fingerprint ${"%04x:%04x".format(dev.vendorId, dev.productId)}")
        Thread {
            val payload = try {
                if (usbKind(dev) == "ethernet") lanProbe() else readUsb(dev)
            } catch (e: Exception) { "capture failed: ${e.message}" }
            if (payload.isBlank()) log("(no bytes captured — device silent, still fingerprinting)", dim)
            runOnUiThread {
                streamPost("/zeroday/field-stream", usbDescriptor(dev, payload.take(12000)))
            }
            usbStreaming.set(false)
        }.start()
    }

    private fun auditApps(ctx: Context) {
        log("> on-device package inventory (third-party, exported)")
        Thread {
            val pm = packageManager
            val out = org.json.JSONArray()
            val flagged = pm.getInstalledPackages(android.content.pm.PackageManager.GET_SERVICES or android.content.pm.PackageManager.GET_RECEIVERS or android.content.pm.PackageManager.GET_ACTIVITIES)
            var scanned = 0
            for (p in flagged) {
                val app = p.applicationInfo ?: continue
                if (app.flags and android.content.pm.ApplicationInfo.FLAG_SYSTEM != 0) continue
                val comps = org.json.JSONArray()
                fun add(list: Array<out android.content.pm.ComponentInfo>?, type: String) {
                    list?.forEach { c ->
                        if (c != null && c.exported) {
                            val perm = runCatching {
                                when (c) {
                                    is android.content.pm.ActivityInfo -> c.permission
                                    is android.content.pm.ServiceInfo -> c.permission
                                    else -> c.javaClass.getMethod("getPermission").invoke(c) as? String
                                }
                            }.getOrNull() ?: ""
                            comps.put(JSONObject().put("type", type).put("name", c.name).put("permission", perm))
                        }
                    }
                }
                add(p.activities, "activity")
                add(p.services, "service")
                add(p.receivers, "receiver")
                add(p.providers, "provider")
                if (comps.length() == 0 && app.flags and android.content.pm.ApplicationInfo.FLAG_DEBUGGABLE == 0) continue
                scanned++
                out.put(JSONObject()
                    .put("package", p.packageName)
                    .put("label", runCatching { pm.getApplicationLabel(app).toString() }.getOrDefault(p.packageName))
                    .put("debuggable", app.flags and android.content.pm.ApplicationInfo.FLAG_DEBUGGABLE != 0)
                    .put("backup", app.flags and android.content.pm.ApplicationInfo.FLAG_ALLOW_BACKUP != 0)
                    .put("exported", comps))
            }
            log("scanned $scanned apps, posting inventory", dim)
            runOnUiThread {
                streamPost("/zeroday/device-inventory", JSONObject().put("device", android.os.Build.MODEL).put("packages", out))
            }
        }.start()
    }

    private fun renderFindings(target: LinearLayout) {
        vaultTarget = target
        Thread {
            val r = call("/zeroday/findings", "GET")
            val arr = r?.optJSONArray("findings")
            runOnUiThread {
                val findingsBox = target
                findingsBox.removeAllViews()
                if (arr == null || arr.length() == 0) {
                    findingsBox.addView(tv("no confirmed findings yet", 10f, dim, false)); return@runOnUiThread
                }
                for (i in 0 until arr.length()) {
                    val f = arr.getJSONObject(i)
                    val box = cardBox(red)
                    box.addView(tv("${f.optString("severity").uppercase()} · CONFIRMED", 10f, if (f.optString("severity") == "high") red else amber, true))
                    box.addView(tv(f.optString("title"), 12f, Color.WHITE, true))
                    box.addView(tv(f.optString("repro"), 10f, dim, false))
                    val row = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
                    row.addView(tool("COPY") {
                        val cm = getSystemService(CLIPBOARD_SERVICE) as android.content.ClipboardManager
                        cm.setPrimaryClip(android.content.ClipData.newPlainText("repro", f.optString("repro")))
                        log("copied reproducer", dim)
                    })
                    row.addView(tool("REPLAY POC") { replay(f.optString("id"), "/zeroday/replay/") })
                    row.addView(tool("VERIFY PATCH") { replay(f.optString("id"), "/zeroday/verify-patch/") })
                    box.addView(row)
                    findingsBox.addView(box)
                }
            }
        }.start()
    }

    private fun loadFindings() {
        vaultTarget?.let { renderFindings(it) }
    }

    private fun replay(id: String, prefix: String) {
        log("> $prefix$id")
        Thread {
            val r = call(prefix + android.net.Uri.encode(id), "POST", JSONObject())
            runOnUiThread { log(r?.optString("evidence")?.take(300) ?: r?.optString("error") ?: "done", if (r?.optBoolean("confirmed") == true || r?.optBoolean("verified") == true) red else amber) }
        }.start()
    }
}
