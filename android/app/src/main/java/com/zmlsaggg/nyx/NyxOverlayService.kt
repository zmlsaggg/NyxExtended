package com.zmlsaggg.nyx

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.graphics.Color
import android.graphics.PixelFormat
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.provider.Settings
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputMethodManager
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import java.util.Locale
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Android port of the Windows Nyx HUD:
 *
 *       animated Nocturne orb
 *                |
 *       [ Ask Nyx…          mic  send ]
 *                |
 *       optional response card
 *
 * The widget remains in this compact composition at all times. Settings are a separate
 * screen, never the default expanded UI.
 */
class NyxOverlayService : Service() {
    private lateinit var windowManager: WindowManager
    private lateinit var windowParams: WindowManager.LayoutParams
    private lateinit var root: LinearLayout
    private lateinit var orb: NyxOrbView
    private lateinit var promptInput: EditText
    private lateinit var micButton: TextView
    private lateinit var sendButton: TextView
    private lateinit var statusText: TextView
    private lateinit var replyCard: LinearLayout
    private lateinit var replyText: TextView
    private lateinit var replyActionButton: TextView
    private var replyAction: (() -> Unit)? = null

    private val ui = Handler(Looper.getMainLooper())
    private val worker: ExecutorService = Executors.newSingleThreadExecutor()
    private val cancelled = AtomicBoolean(false)
    private var active = false
    private var speechRecognizer: SpeechRecognizer? = null
    private var speechFinishing = false
    private var skinIndex = 0

    private var dragRawX = 0f
    private var dragRawY = 0f
    private var dragWindowX = 0
    private var dragWindowY = 0
    private var dragged = false

    override fun onCreate() {
        super.onCreate()
        windowManager = getSystemService(WINDOW_SERVICE) as WindowManager
        skinIndex = getSharedPreferences(PREFS, MODE_PRIVATE).getInt("orb_skin", 0)
        createNotificationChannel()
        startAssistantForeground()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (!Settings.canDrawOverlays(this)) {
            Toast.makeText(this, "Nyx: нужно разрешение на отображение поверх окон", Toast.LENGTH_LONG).show()
            stopSelf()
            return START_NOT_STICKY
        }
        if (!::root.isInitialized) attachHud()
        return START_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
        cancelled.set(true)
        try { speechRecognizer?.cancel(); speechRecognizer?.destroy() } catch (_: Exception) { }
        speechRecognizer = null
        speechFinishing = false
        if (::root.isInitialized) {
            try { windowManager.removeView(root) } catch (_: Exception) { }
        }
        worker.shutdownNow()
        super.onDestroy()
    }

    private fun startAssistantForeground() {
        val openApp = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val notification = if (Build.VERSION.SDK_INT >= 26) {
            Notification.Builder(this, CHANNEL_ID)
                .setSmallIcon(android.R.drawable.ic_dialog_info)
                .setContentTitle("Nyx active")
                .setContentText("Nyx HUD is visible above your apps.")
                .setContentIntent(openApp)
                .setOngoing(true)
                .build()
        } else {
            @Suppress("DEPRECATION")
            Notification.Builder(this)
                .setSmallIcon(android.R.drawable.ic_dialog_info)
                .setContentTitle("Nyx active")
                .setContentText("Nyx HUD is visible above your apps.")
                .setContentIntent(openApp)
                .setOngoing(true)
                .build()
        }
        if (Build.VERSION.SDK_INT >= 34) {
            startForeground(NOTIFICATION_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= 26) {
            val channel = NotificationChannel(CHANNEL_ID, "Nyx overlay", NotificationManager.IMPORTANCE_LOW).apply {
                description = "Persistent notification while the Nyx HUD is active."
            }
            (getSystemService(NOTIFICATION_SERVICE) as NotificationManager).createNotificationChannel(channel)
        }
    }

    private fun attachHud() {
        root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(dp(7), dp(3), dp(7), dp(4))
            clipChildren = false
            clipToPadding = false
            background = GradientDrawable().apply { setColor(Color.TRANSPARENT) }
        }

        // Small grab handle lets the user move the entire HUD without needing to drag the orb.
        val dragHandle = FrameLayout(this).apply {
            contentDescription = "Drag Nyx widget"
            isClickable = true
            val grip = View(this@NyxOverlayService).apply {
                background = GradientDrawable().apply {
                    setColor(Color.argb(150, 178, 191, 215))
                    cornerRadius = dp(3).toFloat()
                }
            }
            addView(grip, FrameLayout.LayoutParams(dp(42), dp(4), Gravity.CENTER))
            setOnTouchListener { _, event -> handleHudDrag(event, revealReplyOnTap = false) }
        }
        root.addView(dragHandle, LinearLayout.LayoutParams(dp(76), dp(18)))

        // Orb row: same visual hierarchy as the PC HUD, including subtle skin arrows.
        val orbRow = FrameLayout(this).apply {
            clipChildren = false
            clipToPadding = false
        }
        orb = NyxOrbView(this).apply {
            setSkin(skinIndex)
            setMode(NyxOrbView.Mode.IDLE)
            setOnTouchListener { _, event -> handleOrbTouch(event) }
        }
        val orbSize = dp(104)
        orbRow.addView(orb, FrameLayout.LayoutParams(orbSize, orbSize, Gravity.CENTER))

        orbRow.addView(skinArrow("‹") { cycleSkin(-1) }, FrameLayout.LayoutParams(dp(34), dp(34), Gravity.CENTER_VERTICAL or Gravity.START))
        orbRow.addView(skinArrow("›") { cycleSkin(1) }, FrameLayout.LayoutParams(dp(34), dp(34), Gravity.CENTER_VERTICAL or Gravity.END))
        val settings = hudIcon("⚙", 18f).apply {
            contentDescription = "Nyx settings"
            setOnClickListener {
                startActivity(Intent(this@NyxOverlayService, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            }
        }
        orbRow.addView(settings, FrameLayout.LayoutParams(dp(38), dp(38), Gravity.TOP or Gravity.END))
        root.addView(orbRow, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(104)))

        // Desktop-inspired matte slate prompt pill.
        val promptPill = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(17), dp(2), dp(7), dp(2))
            background = slatePill()
            elevation = dp(9).toFloat()
        }

        promptInput = EditText(this).apply {
            hint = "Ask Nyx…"
            textSize = 15f
            setTextColor(Color.rgb(245, 246, 250))
            setHintTextColor(Color.argb(135, 240, 242, 248))
            typeface = Typeface.create("sans-serif", Typeface.NORMAL)
            setPadding(0, 0, dp(6), 0)
            background = GradientDrawable().apply { setColor(Color.TRANSPARENT) }
            setSingleLine(true)
            maxLines = 1
            imeOptions = EditorInfo.IME_ACTION_SEND
            inputType = android.text.InputType.TYPE_CLASS_TEXT or android.text.InputType.TYPE_TEXT_FLAG_CAP_SENTENCES
            isFocusable = true
            isFocusableInTouchMode = true
            setOnEditorActionListener { _, actionId, _ ->
                if (actionId == EditorInfo.IME_ACTION_SEND || actionId == EditorInfo.IME_NULL) {
                    if (active) stopCurrentRun() else sendPrompt()
                    true
                } else false
            }
            setOnClickListener { focusPrompt() }
            setOnFocusChangeListener { _, hasFocus ->
                if (hasFocus) makeWindowFocusable()
            }
        }
        promptPill.addView(promptInput, LinearLayout.LayoutParams(0, dp(48), 1f))

        micButton = hudIcon("♩", 21f).apply {
            contentDescription = "Speak to Nyx"
            setOnClickListener { toggleSpeechInput() }
        }
        promptPill.addView(micButton, LinearLayout.LayoutParams(dp(42), dp(44)))
        sendButton = hudIcon("↑", 23f, accent = true).apply {
            contentDescription = "Send command"
            setOnClickListener { if (active) stopCurrentRun() else sendPrompt() }
        }
        promptPill.addView(sendButton, LinearLayout.LayoutParams(dp(42), dp(44)))
        root.addView(promptPill, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(54))
            .apply { topMargin = dp(1) })

        statusText = TextView(this).apply {
            textSize = 11f
            gravity = Gravity.CENTER
            setTextColor(Color.rgb(170, 184, 209))
            letterSpacing = 0.025f
            visibility = View.GONE
        }
        root.addView(statusText, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(24))
            .apply { topMargin = dp(4) })

        // The reply surface expands down from the prompt, like the PC caption card.
        replyCard = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(17), dp(13), dp(17), dp(13))
            background = slateCard()
            elevation = dp(10).toFloat()
            visibility = View.GONE
        }
        val replyHeader = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        replyHeader.addView(TextView(this).apply {
            text = "NYX"
            textSize = 10f
            letterSpacing = 0.14f
            typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
            setTextColor(Color.rgb(151, 164, 205))
        }, LinearLayout.LayoutParams(0, dp(17), 1f))
        replyHeader.addView(hudIcon("×", 17f).apply {
            contentDescription = "Hide reply"
            setOnClickListener { replyCard.visibility = View.GONE }
        }, LinearLayout.LayoutParams(dp(28), dp(26)))
        replyCard.addView(replyHeader)

        replyText = TextView(this).apply {
            textSize = 14f
            setTextColor(Color.rgb(238, 239, 246))
            typeface = Typeface.create("sans-serif", Typeface.NORMAL)
            setLineSpacing(dp(4).toFloat(), 1f)
            setTextIsSelectable(true)
        }
        replyCard.addView(replyText, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
            .apply { topMargin = dp(5) })

        replyActionButton = TextView(this).apply {
            textSize = 12f
            typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
            gravity = Gravity.CENTER
            setPadding(dp(13), dp(10), dp(13), dp(10))
            setTextColor(Color.rgb(205, 241, 231))
            background = GradientDrawable().apply {
                setColor(Color.rgb(31, 48, 53))
                cornerRadius = dp(12).toFloat()
                setStroke(dp(1), Color.rgb(80, 130, 124))
            }
            visibility = View.GONE
            setOnClickListener { replyAction?.invoke() }
        }
        replyCard.addView(replyActionButton, LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        ).apply { topMargin = dp(11) })
        root.addView(replyCard, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
            .apply { topMargin = dp(9) })

        val display = resources.displayMetrics
        val availableWidth = (display.widthPixels - dp(24)).coerceAtLeast(dp(280))
        windowParams = WindowManager.LayoutParams(
            availableWidth,
            WindowManager.LayoutParams.WRAP_CONTENT,
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
            PixelFormat.TRANSLUCENT
        ).apply {
            gravity = Gravity.TOP or Gravity.START
            val maxX = (display.widthPixels - availableWidth).coerceAtLeast(0)
            val maxY = (display.heightPixels - dp(120)).coerceAtLeast(dp(12))
            x = getSharedPreferences(PREFS, MODE_PRIVATE)
                .getInt("hud_x", maxX / 2).coerceIn(0, maxX)
            y = getSharedPreferences(PREFS, MODE_PRIVATE)
                .getInt("hud_y", dp(72)).coerceIn(dp(12), maxY)
            softInputMode = WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE
            windowAnimations = android.R.style.Animation_Dialog
        }
        windowManager.addView(root, windowParams)
    }

    private fun handleOrbTouch(event: MotionEvent): Boolean =
        handleHudDrag(event, revealReplyOnTap = true)

    private fun handleHudDrag(event: MotionEvent, revealReplyOnTap: Boolean): Boolean {
        when (event.action) {
            MotionEvent.ACTION_DOWN -> {
                dragRawX = event.rawX
                dragRawY = event.rawY
                dragWindowX = windowParams.x
                dragWindowY = windowParams.y
                dragged = false
                return true
            }
            MotionEvent.ACTION_MOVE -> {
                val dx = (event.rawX - dragRawX).toInt()
                val dy = (event.rawY - dragRawY).toInt()
                if (kotlin.math.abs(dx) + kotlin.math.abs(dy) > dp(5)) dragged = true
                if (dragged) {
                    val display = resources.displayMetrics
                    val maxX = (display.widthPixels - root.width).coerceAtLeast(0)
                    val maxY = (display.heightPixels - root.height).coerceAtLeast(dp(20))
                    windowParams.x = (dragWindowX + dx).coerceIn(0, maxX)
                    windowParams.y = (dragWindowY + dy).coerceIn(dp(12), maxY)
                    windowManager.updateViewLayout(root, windowParams)
                }
                return true
            }
            MotionEvent.ACTION_UP -> {
                if (dragged) {
                    getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                        .putInt("hud_x", windowParams.x)
                        .putInt("hud_y", windowParams.y)
                        .apply()
                } else if (revealReplyOnTap) {
                    // A short orb tap toggles voice dictation; dragging still moves the complete HUD.
                    toggleSpeechInput()
                }
                dragged = false
                return true
            }
            MotionEvent.ACTION_CANCEL -> {
                dragged = false
                return true
            }
        }
        return false
    }

    private fun focusPrompt() {
        makeWindowFocusable()
        promptInput.requestFocus()
        promptInput.post {
            try {
                (getSystemService(INPUT_METHOD_SERVICE) as InputMethodManager)
                    .showSoftInput(promptInput, InputMethodManager.SHOW_IMPLICIT)
            } catch (_: Exception) { }
        }
    }

    private fun makeWindowFocusable() {
        if (windowParams.flags and WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE != 0) {
            windowParams.flags = WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL or
                WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN
            windowManager.updateViewLayout(root, windowParams)
        }
    }

    private fun releaseKeyboardFocus() {
        try {
            (getSystemService(INPUT_METHOD_SERVICE) as InputMethodManager)
                .hideSoftInputFromWindow(promptInput.windowToken, 0)
        } catch (_: Exception) { }
        promptInput.clearFocus()
        ui.postDelayed({
            if (::root.isInitialized && !promptInput.hasFocus()) {
                windowParams.flags = WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                    WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN
                try { windowManager.updateViewLayout(root, windowParams) } catch (_: Exception) { }
            }
        }, 180)
    }

    private fun sendPrompt() {
        val command = promptInput.text.toString().trim()
        if (command.isEmpty() || active) return
        promptInput.setText("")
        releaseKeyboardFocus()
        hideReplyAction()

        val useNoApi = BrowserPlaygroundClient.isEnabled(this)
        if (!useNoApi && NyxSecretStore.load(this).isNullOrBlank()) {
            orb.setMode(NyxOrbView.Mode.STOPPED)
            setStatus("Нужен API-ключ")
            appendReply("\n\nNo API отключён, а API-ключ не сохранён. Добавь ключ в настройках или включи режим Auto.")
            showReplyAction("Добавить API-ключ") { openApiSettings() }
            finishRun(error = true)
            return
        }

        // Accessibility is optional for API chat. Browser-backed computer control uses it
        // to fill the public playground composer and read the answer from the visible page.
        val bridgeAtStart = NyxAccessibilityService.instance
        // Capture the user's current app before launching the playground browser.
        val screenAtStart = bridgeAtStart?.readVisibleScreen()
            ?: "Android Accessibility service is not enabled. The assistant can still answer simple requests."
        cancelled.set(false)
        active = true
        updateControls()
        orb.setMode(NyxOrbView.Mode.WORKING)
        setStatus(if (useNoApi) "No API · открываю браузер…" else "Working…")
        appendReply("Ты · " + command + "\nNyx · анализирует запрос…")
        val browserReturnPackage = if (useNoApi) {
            try {
                BrowserPlaygroundClient.openForRequest(this, bridgeAtStart)
            } catch (error: Exception) {
                appendReply("\n\nОшибка · " + (error.message ?: "Не удалось открыть playground"))
                finishRun(error = true)
                return
            }
        } else null

        worker.submit {
            try {
                val accessibilityAvailable = bridgeAtStart != null
                val answer = if (useNoApi) {
                    BrowserPlaygroundClient.ask(
                        this, command, screenAtStart, accessibilityAvailable,
                        status = { message -> ui.post { if (!cancelled.get()) setStatus(message) } },
                        browserAlreadyOpened = true,
                        returnPackageOverride = browserReturnPackage
                    )
                } else {
                    AndroidAgentClient.ask(this, command, screenAtStart, accessibilityAvailable)
                }
                ui.post {
                    if (useNoApi && ::root.isInitialized) root.visibility = View.VISIBLE
                    if (cancelled.get()) return@post
                    appendReply("\n\n" + answer.reply)

                    val activeBridge = NyxAccessibilityService.instance
                    if (activeBridge == null) {
                        if (useNoApi || answer.actions.isNotEmpty() || needsAccessibility(answer.reply, command)) {
                            appendReply("\n\nЧтобы Nyx сама отправляла запросы и читала ответы в браузере, включи для неё управление Android в настройках специальных возможностей. Без него запрос копируется для ручной вставки.")
                            showReplyAction("Настроить управление Android") { openAccessibilitySettings() }
                        }
                        finishRun(error = answer.actions.isNotEmpty())
                        return@post
                    }

                    if (answer.actions.isEmpty()) finishRun()
                    else runActionSequence(activeBridge, answer.actions, 0)
                }
            } catch (error: Exception) {
                ui.post {
                    if (useNoApi && ::root.isInitialized) root.visibility = View.VISIBLE
                    if (!cancelled.get()) {
                        val message = error.message ?: error.javaClass.simpleName
                        if (message.contains("API key", ignoreCase = true) ||
                            message.contains("api-ключ", ignoreCase = true) ||
                            message.contains("API-ключ", ignoreCase = true)
                        ) {
                            appendReply("\n\nДля этого запроса нужен API-ключ. Его можно добавить в настройках выбранного провайдера.")
                            showReplyAction("Добавить API-ключ") { openApiSettings() }
                        } else {
                            appendReply("\n\nОшибка · " + message)
                            if (useNoApi && message.contains("Accessibility", ignoreCase = true)) {
                                showReplyAction("Включить управление браузером") { openAccessibilitySettings() }
                            }
                        }
                        finishRun(error = true)
                    }
                }
            }
        }
        // Keep the floating card from covering the playground input and Send control.
        if (useNoApi && ::root.isInitialized) root.visibility = View.GONE
    }

    private fun needsAccessibility(reply: String, request: String): Boolean {
        val requestText = request.lowercase()
        val replyText = reply.lowercase()
        val actionHints = listOf(
            "открой", "запусти", "нажми", "кликни", "включи", "выключи", "перейди",
            "переключи", "прокрути", "пролистай", "свайп", "введи", "закрой",
            "open ", "launch ", "tap ", "click ", "turn on", "turn off", "go to",
            "scroll", "swipe", "type "
        )
        val refusalHints = listOf(
            "нет доступа", "не могу управлять", "не могу получить доступ", "не вижу экран",
            "не удалось получить доступ", "нужно разрешение", "специальных возможностей",
            "accessibility", "can't access", "cannot access", "can't control", "cannot control",
            "permission"
        )
        return actionHints.any { requestText.contains(it) } || refusalHints.any { replyText.contains(it) }
    }

    private fun openApiSettings() {
        startActivity(
            Intent(this, MainActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP)
                .putExtra("focus_api_key", true)
        )
    }

    private fun openAccessibilitySettings() {
        appendReply("\nОткрою системную страницу специальных возможностей. Найди Nyx и включи службу; Android покажет собственное предупреждение для подтверждения.")
        startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
    }

    private fun showReplyAction(title: String, action: () -> Unit) {
        replyActionButton.text = title
        replyAction = action
        replyActionButton.visibility = View.VISIBLE
        root.post {
            try { windowManager.updateViewLayout(root, windowParams) } catch (_: Exception) { }
        }
    }

    private fun hideReplyAction() {
        if (::replyActionButton.isInitialized) {
            replyActionButton.visibility = View.GONE
            replyAction = null
        }
    }

    private fun runActionSequence(bridge: NyxAccessibilityService, actions: List<NyxAction>, index: Int) {
        if (cancelled.get()) return
        if (index >= actions.size) {
            finishRun()
            return
        }
        val action = actions[index]
        val outcome = executeAction(bridge, action)
        appendReply("\n${index + 1}. ${action.type}: ${if (outcome.first) "готово" else "не выполнено"} — ${outcome.second}")
        if (!outcome.first) {
            finishRun(error = true)
            return
        }
        if (index + 1 >= actions.size) {
            finishRun()
            return
        }
        val delay = if (action.type == "open_app" || action.type == "open_setting") 1350L else 500L
        ui.postDelayed({
            if (NyxAccessibilityService.instance === bridge && !cancelled.get()) {
                runActionSequence(bridge, actions, index + 1)
            } else if (!cancelled.get()) {
                appendReply("\nДействия остановлены: служба доступности отключилась.")
                finishRun(error = true)
            }
        }, delay)
    }

    private fun executeAction(
        bridge: NyxAccessibilityService,
        action: NyxAction
    ): Pair<Boolean, String> {
        val value = action.value.trim()
        return when (action.type) {
            "back", "home", "recents", "notifications", "quick_settings" ->
                bridge.global(action.type) to "системное действие ${action.type}"
            "open_app" ->
                bridge.launchApp(value) to "открыть приложение: $value"
            "open_setting" ->
                bridge.openSetting(value) to "открыть системную настройку: $value"
            "tap_text" -> {
                if (isSensitiveControl(value)) {
                    false to "защищённое действие — проверь экран и подтверди вручную"
                } else {
                    bridge.tapText(value) to "элемент: $value"
                }
            }
            "type_text" -> bridge.typeIntoFocusedField(value) to "ввод в активное поле"
            "scroll_up" -> bridge.scroll("up") to "прокрутка вверх"
            "scroll_down" -> bridge.scroll("down") to "прокрутка вниз"
            "swipe_up" -> bridge.swipe("up") to "свайп вверх"
            "swipe_down" -> bridge.swipe("down") to "свайп вниз"
            "swipe_left" -> bridge.swipe("left") to "свайп влево"
            "swipe_right" -> bridge.swipe("right") to "свайп вправо"
            else -> false to "неизвестное действие"
        }
    }

    private fun isSensitiveControl(label: String): Boolean {
        val value = label.lowercase()
        val blocked = listOf(
            "delete", "remove", "buy", "purchase", "pay", "payment", "send", "submit",
            "uninstall", "install", "allow", "grant", "confirm", "factory reset", "erase data",
            "удалить", "убрать", "купить", "оплатить", "платёж", "отправить", "подтвердить",
            "разрешить", "предоставить", "сброс до завод", "стереть данные", "очистить данные"
        )
        return blocked.any(value::contains)
    }

    private fun finishRun(error: Boolean = false) {
        active = false
        updateControls()
        orb.setMode(if (error) NyxOrbView.Mode.STOPPED else NyxOrbView.Mode.DONE)
        setStatus(if (error) "Needs attention" else "Done")
        ui.postDelayed({
            if (!active && ::orb.isInitialized) {
                orb.setMode(NyxOrbView.Mode.IDLE)
                statusText.visibility = View.GONE
            }
        }, 1900)
    }

    private fun stopCurrentRun() {
        cancelled.set(true)
        active = false
        updateControls()
        orb.setMode(NyxOrbView.Mode.STOPPED)
        setStatus("Stopped")
        appendReply("\nОстановлено пользователем.")
        ui.postDelayed({
            if (!active && ::orb.isInitialized) {
                orb.setMode(NyxOrbView.Mode.IDLE)
                statusText.visibility = View.GONE
            }
        }, 1500)
    }

    private fun toggleSpeechInput() {
        if (active) return
        val current = speechRecognizer
        if (current != null) {
            if (speechFinishing) return
            speechFinishing = true
            updateControls()
            setStatus("Recognizing…")
            try {
                current.stopListening()
            } catch (_: Exception) {
                releaseSpeechRecognizer()
                setStatus("Не удалось завершить диктовку")
                orb.setMode(NyxOrbView.Mode.IDLE)
            }
            return
        }
        startSpeechInput()
    }

    private fun startSpeechInput() {
        if (active || speechRecognizer != null) return
        speechFinishing = false
        if (checkSelfPermission(android.Manifest.permission.RECORD_AUDIO) != android.content.pm.PackageManager.PERMISSION_GRANTED) {
            setStatus("Разреши микрофон в приложении Nyx")
            startActivity(Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            return
        }
        if (!SpeechRecognizer.isRecognitionAvailable(this)) {
            setStatus("Распознавание речи недоступно")
            return
        }
        try {
            speechRecognizer?.destroy()
            speechRecognizer = SpeechRecognizer.createSpeechRecognizer(this).apply {
                setRecognitionListener(object : RecognitionListener {
                    override fun onReadyForSpeech(params: Bundle?) {
                        speechFinishing = false
                        orb.setMode(NyxOrbView.Mode.VOICE)
                        updateControls()
                        setStatus("Listening…")
                    }
                    override fun onBeginningOfSpeech() { setStatus("Listening…") }
                    override fun onRmsChanged(rmsdB: Float) = Unit
                    override fun onBufferReceived(buffer: ByteArray?) = Unit
                    override fun onEndOfSpeech() {
                        speechFinishing = true
                        updateControls()
                        setStatus("Recognizing…")
                    }
                    override fun onError(error: Int) {
                        orb.setMode(NyxOrbView.Mode.IDLE)
                        releaseSpeechRecognizer()
                        setStatus("Голос не распознан · попробуй ещё раз")
                    }
                    override fun onResults(results: Bundle?) {
                        orb.setMode(NyxOrbView.Mode.IDLE)
                        val text = results?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)?.firstOrNull().orEmpty()
                        releaseSpeechRecognizer()
                        if (text.isNotBlank()) {
                            promptInput.setText(text)
                            sendPrompt()
                        } else {
                            setStatus("Не удалось распознать речь")
                        }
                    }
                    override fun onPartialResults(partialResults: Bundle?) {
                        val partial = partialResults?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)?.firstOrNull()
                        if (!partial.isNullOrBlank()) {
                            promptInput.setText(partial)
                            promptInput.setSelection(promptInput.text.length)
                        }
                    }
                    override fun onEvent(eventType: Int, params: Bundle?) = Unit
                })
            }
            val intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
                putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
                putExtra(RecognizerIntent.EXTRA_LANGUAGE, Locale.getDefault().toLanguageTag())
                putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true)
                putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 3)
                putExtra(RecognizerIntent.EXTRA_PROMPT, "Скажи команду для Nyx")
            }
            speechRecognizer?.startListening(intent)
            updateControls()
        } catch (error: Exception) {
            orb.setMode(NyxOrbView.Mode.IDLE)
            releaseSpeechRecognizer()
            setStatus("Микрофон недоступен: ${error.message ?: "ошибка"}")
        }
    }

    private fun releaseSpeechRecognizer() {
        val recognizer = speechRecognizer
        speechRecognizer = null
        speechFinishing = false
        updateControls()
        if (recognizer != null) ui.post {
            try { recognizer.cancel() } catch (_: Exception) { }
            try { recognizer.destroy() } catch (_: Exception) { }
        }
    }

    private fun updateControls() {
        sendButton.text = if (active) "■" else "↑"
        sendButton.contentDescription = if (active) "Stop Nyx" else "Send command"
        val dictating = speechRecognizer != null
        micButton.text = when {
            !dictating -> "♩"
            speechFinishing -> "…"
            else -> "■"
        }
        micButton.contentDescription = when {
            !dictating -> "Start voice input"
            speechFinishing -> "Finishing voice input"
            else -> "Finish voice input"
        }
        micButton.isEnabled = !active
        micButton.alpha = if (active) 0.35f else 1f
    }

    private fun setStatus(text: String) {
        statusText.text = text
        statusText.visibility = View.VISIBLE
    }

    private fun appendReply(line: String) {
        val previous = if (::replyText.isInitialized) replyText.text.toString() else ""
        val combined = (previous + line).takeLast(2600)
        replyText.text = combined
        replyCard.visibility = View.VISIBLE
        if (::root.isInitialized) {
            root.post {
                try { windowManager.updateViewLayout(root, windowParams) } catch (_: Exception) { }
            }
        }
    }

    private fun cycleSkin(delta: Int) {
        skinIndex = (skinIndex + delta + NyxOrbView.SKIN_NAMES.size) % NyxOrbView.SKIN_NAMES.size
        orb.setSkin(skinIndex)
        getSharedPreferences(PREFS, MODE_PRIVATE).edit().putInt("orb_skin", skinIndex).apply()
        Toast.makeText(this, "Облик: " + orb.getSkinName(), Toast.LENGTH_SHORT).show()
    }

    private fun handleUnusedTap() = Unit

    private fun skinArrow(glyph: String, onClick: () -> Unit): TextView =
        hudIcon(glyph, 25f).apply {
            alpha = 0.43f
            contentDescription = if (glyph == "‹") "Previous orb skin" else "Next orb skin"
            setOnClickListener { onClick() }
        }

    private fun hudIcon(glyph: String, size: Float, accent: Boolean = false): TextView =
        TextView(this).apply {
            text = glyph
            gravity = Gravity.CENTER
            textSize = size
            typeface = Typeface.create("sans-serif-light", Typeface.NORMAL)
            setTextColor(if (accent) Color.rgb(191, 207, 255) else Color.rgb(224, 228, 240))
            if (accent) background = GradientDrawable().apply {
                setColor(Color.rgb(38, 42, 59))
                cornerRadius = dp(22).toFloat()
                setStroke(dp(1), Color.rgb(66, 72, 100))
            }
            isClickable = true
            isFocusable = true
        }

    private fun slatePill() = GradientDrawable(
        GradientDrawable.Orientation.TL_BR,
        intArrayOf(Color.argb(236, 39, 53, 76), Color.argb(226, 18, 27, 44))
    ).apply {
        cornerRadius = dp(30).toFloat()
        setStroke(dp(1), Color.argb(82, 224, 240, 255))
    }

    private fun slateCard() = GradientDrawable(
        GradientDrawable.Orientation.TL_BR,
        intArrayOf(Color.argb(230, 34, 49, 70), Color.argb(218, 16, 25, 42))
    ).apply {
        cornerRadius = dp(22).toFloat()
        setStroke(dp(1), Color.argb(76, 222, 239, 255))
    }

    private fun dp(value: Int) = (value * resources.displayMetrics.density).toInt()

    companion object {
        private const val CHANNEL_ID = "nyx_android_overlay"
        private const val NOTIFICATION_ID = 7104
        private const val PREFS = "nyx_android_settings"
    }
}
