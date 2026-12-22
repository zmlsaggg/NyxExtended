package com.zmlsaggg.nyx

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.graphics.Color
import android.graphics.PixelFormat
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.provider.Settings
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputMethodManager
import android.content.Context
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import java.util.concurrent.Executors

class NyxOverlayService : Service() {
    private lateinit var windowManager: WindowManager
    private lateinit var windowParams: WindowManager.LayoutParams
    private lateinit var root: FrameLayout
    private lateinit var orb: TextView
    private lateinit var panel: LinearLayout
    private lateinit var transcript: TextView
    private lateinit var promptInput: EditText
    private val ui = Handler(Looper.getMainLooper())
    private val worker = Executors.newSingleThreadExecutor()
    private var expanded = false
    private var startRawX = 0f
    private var startRawY = 0f
    private var startWindowX = 0
    private var startWindowY = 0
    private var dragged = false

    override fun onCreate() {
        super.onCreate()
        windowManager = getSystemService(WINDOW_SERVICE) as WindowManager
        createNotificationChannel()
        startAssistantForeground()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (!Settings.canDrawOverlays(this)) {
            Toast.makeText(this, "Nyx: нужно разрешение на отображение поверх окон", Toast.LENGTH_LONG).show()
            stopSelf()
            return START_NOT_STICKY
        }
        if (!::root.isInitialized) attachOverlay()
        return START_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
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
                .setContentTitle("Nyx активна")
                .setContentText("Плавающий Android-ассистент работает. Нажми, чтобы открыть настройки.")
                .setContentIntent(openApp)
                .setOngoing(true)
                .build()
        } else {
            @Suppress("DEPRECATION")
            Notification.Builder(this)
                .setSmallIcon(android.R.drawable.ic_dialog_info)
                .setContentTitle("Nyx активна")
                .setContentText("Плавающий Android-ассистент работает.")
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
                description = "Persistent notification while the Nyx floating assistant is active."
            }
            (getSystemService(NOTIFICATION_SERVICE) as NotificationManager).createNotificationChannel(channel)
        }
    }

    private fun attachOverlay() {
        root = FrameLayout(this).apply { clipChildren = false; clipToPadding = false }
        orb = TextView(this).apply {
            text = "N"
            textSize = 25f
            gravity = Gravity.CENTER
            typeface = Typeface.create("sans-serif-black", Typeface.BOLD)
            setTextColor(Color.rgb(224, 255, 246))
            background = GradientDrawable(
                GradientDrawable.Orientation.TL_BR,
                intArrayOf(Color.rgb(55, 181, 145), Color.rgb(19, 77, 78), Color.rgb(20, 26, 40))
            ).apply {
                shape = GradientDrawable.OVAL
                setStroke(dp(2), Color.rgb(145, 255, 217))
            }
            elevation = dp(12).toFloat()
            setOnTouchListener { _, event -> handleOrbTouch(event) }
        }
        panel = buildPanel()
        panel.visibility = View.GONE
        root.addView(panel, FrameLayout.LayoutParams(dp(324), dp(480), Gravity.TOP or Gravity.START))
        root.addView(orb, FrameLayout.LayoutParams(dp(66), dp(66), Gravity.TOP or Gravity.START))
        windowParams = WindowManager.LayoutParams(
            dp(66), dp(66),
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
            PixelFormat.TRANSLUCENT
        ).apply {
            gravity = Gravity.TOP or Gravity.START
            x = dp(18)
            y = dp(170)
        }
        windowManager.addView(root, windowParams)
    }

    private fun buildPanel(): LinearLayout {
        val outer = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(14), dp(13), dp(14), dp(13))
            background = rounded(Color.rgb(12, 16, 25), 22, Color.rgb(67, 117, 111))
            elevation = dp(16).toFloat()
        }

        val header = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        val title = TextView(this).apply {
            text = "NYX  /  ANDROID"
            textSize = 14f
            letterSpacing = 0.08f
            typeface = Typeface.create("sans-serif-black", Typeface.BOLD)
            setTextColor(Color.rgb(150, 255, 216))
        }
        header.addView(title, LinearLayout.LayoutParams(0, dp(36), 1f))
        header.addView(chip("Свернуть") { collapsePanel() }, wrap())
        header.addView(chip("×") { stopSelf() }, marginStart(6))
        outer.addView(header)

        val status = TextView(this).apply {
            text = "Команды Android · AI + Accessibility"
            textSize = 11f
            setTextColor(Color.rgb(133, 151, 170))
        }
        outer.addView(status, margin(top = 2, bottom = 8))

        val messageScroll = ScrollView(this).apply {
            isFillViewport = true
            background = rounded(Color.rgb(20, 26, 38), 13)
            setPadding(dp(10), dp(8), dp(10), dp(8))
        }
        transcript = TextView(this).apply {
            text = "Nyx подключена.\n\nНапример: «Открой YouTube», «Включи быстрые настройки», «Нажми Поиск и введи коты».\n\nСначала включи Nyx Accessibility в системных настройках."
            textSize = 13f
            setTextColor(Color.rgb(218, 227, 238))
            setLineSpacing(dp(3).toFloat(), 1f)
        }
        messageScroll.addView(transcript)
        outer.addView(messageScroll, LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f
        ).apply { bottomMargin = dp(10) })

        promptInput = EditText(this).apply {
            hint = "Скажи Nyx, что сделать с телефоном…"
            textSize = 13f
            setTextColor(Color.WHITE)
            setHintTextColor(Color.rgb(118, 130, 148))
            setPadding(dp(11), dp(10), dp(11), dp(10))
            background = rounded(Color.rgb(29, 37, 51), 12, Color.rgb(49, 64, 79))
            minLines = 2
            maxLines = 3
            imeOptions = EditorInfo.IME_ACTION_SEND
            setOnEditorActionListener { _, actionId, _ ->
                if (actionId == EditorInfo.IME_ACTION_SEND) { sendPrompt(); true } else false
            }
        }
        outer.addView(promptInput, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(74))
            .apply { bottomMargin = dp(8) })

        val sendRow = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        sendRow.addView(chip("Отправить") { sendPrompt() }, LinearLayout.LayoutParams(0, dp(40), 1f))
        sendRow.addView(chip("Экран") { showScreenContext() }, marginStart(7))
        outer.addView(sendRow, margin(bottom = 8))

        val shortcuts = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        shortcuts.addView(chip("Назад") { runShortcut("back") }, LinearLayout.LayoutParams(0, dp(36), 1f))
        shortcuts.addView(chip("Домой") { runShortcut("home") }, LinearLayout.LayoutParams(0, dp(36), 1f).apply { leftMargin = dp(5) })
        shortcuts.addView(chip("Уведомления") { runShortcut("notifications") }, LinearLayout.LayoutParams(0, dp(36), 1.35f).apply { leftMargin = dp(5) })
        outer.addView(shortcuts)
        return outer
    }

    private fun handleOrbTouch(event: MotionEvent): Boolean {
        when (event.action) {
            MotionEvent.ACTION_DOWN -> {
                startRawX = event.rawX
                startRawY = event.rawY
                startWindowX = windowParams.x
                startWindowY = windowParams.y
                dragged = false
                return true
            }
            MotionEvent.ACTION_MOVE -> {
                val dx = (event.rawX - startRawX).toInt()
                val dy = (event.rawY - startRawY).toInt()
                if (kotlin.math.abs(dx) + kotlin.math.abs(dy) > dp(5)) dragged = true
                if (dragged) {
                    windowParams.x = startWindowX + dx
                    windowParams.y = startWindowY + dy
                    windowManager.updateViewLayout(root, windowParams)
                }
                return true
            }
            MotionEvent.ACTION_UP -> {
                if (!dragged) expandPanel()
                return true
            }
        }
        return false
    }

    private fun expandPanel() {
        if (expanded) return
        expanded = true
        orb.visibility = View.GONE
        panel.visibility = View.VISIBLE
        windowParams.width = dp(324)
        windowParams.height = dp(480)
        windowParams.flags = WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL or
            WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN
        windowParams.softInputMode = WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE
        windowManager.updateViewLayout(root, windowParams)
    }

    private fun collapsePanel() {
        if (!expanded) return
        try {
            (getSystemService(INPUT_METHOD_SERVICE) as InputMethodManager).hideSoftInputFromWindow(promptInput.windowToken, 0)
        } catch (_: Exception) { }
        expanded = false
        panel.visibility = View.GONE
        orb.visibility = View.VISIBLE
        windowParams.width = dp(66)
        windowParams.height = dp(66)
        windowParams.flags = WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
            WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN
        windowManager.updateViewLayout(root, windowParams)
    }

    private fun sendPrompt() {
        val command = promptInput.text.toString().trim()
        if (command.isEmpty()) return
        promptInput.setText("")
        append("Ты: $command")
        val bridge = NyxAccessibilityService.instance
        if (bridge == null) {
            append("Nyx: включи «Nyx accessibility bridge» в Настройки → Спец. возможности. Без этого Android не разрешает управлять элементами экрана.")
            return
        }
        append("Nyx: анализирую экран и команду…")
        worker.submit {
            try {
                val screen = bridge.readVisibleScreen()
                val answer = AndroidAgentClient.ask(this, command, screen)
                ui.post {
                    append("Nyx: ${answer.reply}")
                    if (answer.actions.isEmpty()) {
                        append("Действий не требуется.")
                    } else {
                        runActionSequence(bridge, answer.actions, 0)
                    }
                }
            } catch (error: Exception) {
                ui.post { append("Ошибка: ${error.message ?: error.javaClass.simpleName}") }
            }
        }
    }

    private fun runActionSequence(
        bridge: NyxAccessibilityService,
        actions: List<NyxAction>,
        index: Int
    ) {
        if (index >= actions.size) return
        val action = actions[index]
        val outcome = executeAction(bridge, action)
        append("${index + 1}. ${action.type}: ${if (outcome.first) "выполнено" else "не выполнено"} — ${outcome.second}")
        if (!outcome.first || index + 1 >= actions.size) return
        val delay = if (action.type == "open_app" || action.type == "open_setting") 1200L else 500L
        ui.postDelayed({
            if (NyxAccessibilityService.instance === bridge) {
                runActionSequence(bridge, actions, index + 1)
            } else {
                append("Действия остановлены: служба доступности отключилась.")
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
                bridge.launchApp(value) to if (value.isBlank()) "не указано приложение" else "запрос открытия: $value"
            "open_setting" ->
                bridge.openSetting(value) to "открыть системную настройку: $value"
            "tap_text" -> {
                if (isSensitiveControl(value)) {
                    false to "защищённое действие. Проверь экран и нажми вручную."
                } else {
                    bridge.tapText(value) to "элемент: $value"
                }
            }
            "type_text" ->
                bridge.typeIntoFocusedField(value) to "ввод в активное поле"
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

    private fun showScreenContext() {
        val bridge = NyxAccessibilityService.instance
        if (bridge == null) {
            append("Nyx: Accessibility пока не включён.")
            return
        }
        append("Экран сейчас:\n${bridge.readVisibleScreen(2200)}")
    }

    private fun runShortcut(action: String) {
        val bridge = NyxAccessibilityService.instance
        if (bridge == null) append("Включи Nyx Accessibility в системных настройках.")
        else append(if (bridge.global(action)) "Nyx: $action" else "Nyx: Android отклонил действие $action")
    }

    private fun append(line: String) {
        if (!::transcript.isInitialized) return
        transcript.append("\n\n$line")
        val parent = transcript.parent
        if (parent is ScrollView) parent.post { parent.fullScroll(View.FOCUS_DOWN) }
    }

    private fun chip(title: String, onClick: () -> Unit): TextView =
        TextView(this).apply {
            text = title
            gravity = Gravity.CENTER
            textSize = 12f
            typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
            setTextColor(Color.rgb(206, 243, 230))
            background = rounded(Color.rgb(34, 57, 61), 11, Color.rgb(63, 109, 101))
            setPadding(dp(9), dp(7), dp(9), dp(7))
            isClickable = true
            isFocusable = true
            setOnClickListener { onClick() }
        }

    private fun rounded(color: Int, radiusDp: Int, stroke: Int? = null) = GradientDrawable().apply {
        setColor(color)
        cornerRadius = dp(radiusDp).toFloat()
        if (stroke != null) setStroke(dp(1), stroke)
    }

    private fun dp(value: Int) = (value * resources.displayMetrics.density).toInt()

    private fun wrap() = LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, dp(36))
    private fun margin(top: Int = 0, bottom: Int = 0) = LinearLayout.LayoutParams(
        ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
    ).apply { topMargin = dp(top); bottomMargin = dp(bottom) }
    private fun marginStart(value: Int) = LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, dp(36)).apply {
        leftMargin = dp(value)
    }

    companion object {
        private const val CHANNEL_ID = "nyx_android_overlay"
        private const val NOTIFICATION_ID = 7104
    }
}
