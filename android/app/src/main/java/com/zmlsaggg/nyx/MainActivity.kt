package com.zmlsaggg.nyx

import android.app.Activity
import android.content.Intent
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Spinner
import android.widget.TextView
import android.widget.Toast

class MainActivity : Activity() {
    private lateinit var provider: Spinner
    private lateinit var endpoint: EditText
    private lateinit var model: EditText
    private lateinit var apiKey: EditText
    private lateinit var permissionsStatus: TextView
    private lateinit var noApiMode: Spinner
    private lateinit var noApiSite: Spinner
    private lateinit var noApiStatus: TextView

    private val providers = listOf("Gemini", "OpenAI", "Grok", "OpenRouter")
    private val noApiModes = listOf("Auto", "On", "Off")
    private val playgrounds = listOf("DeepSeek", "Qwen", "Google AI Mode")
    private var providerInitialized = false
    private var lastProvider = "Gemini"

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        buildScreen()
        loadSettings()
        focusApiKeyIfRequested()
        refreshPermissions()
        val permissionsToRequest = mutableListOf<String>()
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS) != android.content.pm.PackageManager.PERMISSION_GRANTED
        ) {
            permissionsToRequest.add(android.Manifest.permission.POST_NOTIFICATIONS)
        }
        if (checkSelfPermission(android.Manifest.permission.RECORD_AUDIO) != android.content.pm.PackageManager.PERMISSION_GRANTED) {
            permissionsToRequest.add(android.Manifest.permission.RECORD_AUDIO)
        }
        if (permissionsToRequest.isNotEmpty()) {
            requestPermissions(permissionsToRequest.toTypedArray(), 40)
        }
    }

    private fun buildScreen() {
        val scroll = ScrollView(this).apply {
            background = GradientDrawable(
                GradientDrawable.Orientation.TL_BR,
                intArrayOf(Color.rgb(7, 11, 22), Color.rgb(13, 26, 39), Color.rgb(7, 13, 24))
            )
            isFillViewport = true
            clipToPadding = false
        }
        val page = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(22), dp(28), dp(22), dp(28))
        }
        scroll.addView(page)

        val brand = TextView(this).apply {
            text = "NYX"
            textSize = 34f
            letterSpacing = 0.22f
            typeface = Typeface.create("sans-serif-black", Typeface.BOLD)
            setTextColor(Color.rgb(220, 255, 244))
        }
        page.addView(brand)
        page.addView(label("ANDROID SYSTEM AGENT  /  EARLY ACCESS", 11f, Color.rgb(115, 224, 188)).apply {
            letterSpacing = 0.12f
        }, margin(top = 2, bottom = 22))

        page.addView(card().apply {
            addView(label("Твой Android — под управлением Nyx", 20f, Color.WHITE, true))
            addView(label(
                "Запусти плавающий виджет поверх любого приложения. Nyx сможет открывать приложения, нажимать элементы, вводить текст, листать экран и вызывать системную навигацию.",
                14f, Color.rgb(183, 191, 205)
            ), margin(top = 10))
        }, margin(bottom = 14))

        page.addView(card().apply {
            addView(label("1. РАЗРЕШЕНИЯ ANDROID", 12f, Color.rgb(115, 224, 188), true))
            permissionsStatus = label("Проверяем разрешения…", 14f, Color.WHITE).also {
                addView(it, margin(top = 10, bottom = 12))
            }
            addView(actionButton("Включить управление экраном (необязательно)") {
                startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS))
            }, margin(bottom = 9))
            addView(actionButton("Разрешить отображение поверх окон") {
                if (!Settings.canDrawOverlays(this@MainActivity)) {
                    startActivity(Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION, Uri.parse("package:$packageName")))
                } else {
                    refreshPermissions()
                    toast("Разрешение уже выдано")
                }
            })
            addView(label(
                "Управление экраном нужно только для чтения интерфейса и нажатий внутри приложений. Его можно не включать при первом запуске: без него Nyx всё равно работает как AI-чат. Android сам показывает экран подтверждения.",
                12f, Color.rgb(140, 150, 166)
            ), margin(top = 10))
        }, margin(bottom = 14))

        page.addView(card().apply {
            addView(label("2. NO API · BROWSER PLAYGROUND", 12f, Color.rgb(142, 214, 255), true))
            addView(label(
                "Nyx использует публичный чат в обычном браузере — ключ не нужен. В Auto режим включается, только когда API-ключ не сохранён. При появлении ключа Auto возвращается к API. On принудительно использует playground, Off отключает его.",
                14f, Color.rgb(190, 202, 220)
            ), margin(top = 10))
            addView(label("Режим", 13f, Color.rgb(183, 191, 205)), margin(top = 14, bottom = 5))
            noApiMode = Spinner(this@MainActivity).apply {
                adapter = ArrayAdapter(this@MainActivity, android.R.layout.simple_spinner_dropdown_item, noApiModes)
                background = glassInput()
            }
            addView(noApiMode, matchWrap())
            addView(label("Playground", 13f, Color.rgb(183, 191, 205)), margin(top = 12, bottom = 5))
            noApiSite = Spinner(this@MainActivity).apply {
                adapter = ArrayAdapter(this@MainActivity, android.R.layout.simple_spinner_dropdown_item, playgrounds)
                background = glassInput()
            }
            addView(noApiSite, matchWrap())
            noApiStatus = label("", 12f, Color.rgb(151, 190, 218)).apply { setLineSpacing(dp(2).toFloat(), 1f) }
            addView(noApiStatus, margin(top = 10))
            addView(actionButton("Сохранить режим No API") { saveNoApiSettings() }, margin(top = 12))
            addView(actionButton("Открыть playground в браузере", secondary = true) {
                try {
                    BrowserPlaygroundClient.openSelectedSite(this@MainActivity)
                } catch (error: Exception) {
                    toast(error.message ?: "Не удалось открыть браузер")
                }
            }, margin(top = 9))
            addView(label(
                "Сайт использует собственные лимиты, аккаунт и CAPTCHA. Playground получает текст запроса и отфильтрованный текст доступного экрана; не используй режим на страницах с личной или конфиденциальной информацией. В Auto сохранённый API-ключ отключает No API.",
                11f, Color.rgb(139, 151, 170)
            ), margin(top = 10))
        }, margin(bottom = 14))

        page.addView(card().apply {
            addView(label("3. AI-ПРОВАЙДЕР", 12f, Color.rgb(115, 224, 188), true))
            addView(label("Провайдер", 13f, Color.rgb(183, 191, 205)), margin(top = 12, bottom = 5))
            provider = Spinner(this@MainActivity).apply {
                adapter = ArrayAdapter(this@MainActivity, android.R.layout.simple_spinner_dropdown_item, providers)
                setSelection(providers.indexOf(prefs().getString("provider", "Gemini")).coerceAtLeast(0))
                setBackgroundColor(Color.rgb(33, 39, 50))
            }
            addView(provider, matchWrap())
            addView(label("API endpoint", 13f, Color.rgb(183, 191, 205)), margin(top = 12, bottom = 5))
            endpoint = input("https://generativelanguage.googleapis.com/v1beta/openai")
            addView(endpoint, matchWrap())
            addView(label("Модель", 13f, Color.rgb(183, 191, 205)), margin(top = 12, bottom = 5))
            model = input("gemini-2.5-flash")
            addView(model, matchWrap())
            addView(label("API key (можно добавить позже)", 13f, Color.rgb(183, 191, 205)), margin(top = 12, bottom = 5))
            apiKey = input("Ключ хранится в Android Keystore", password = true)
            addView(apiKey, matchWrap())
            addView(actionButton("Сохранить настройки провайдера") { saveSettings() }, margin(top = 12))
            addView(label(
                "API-ключ необязательно вводить при установке. Когда ключ сохранён, режим Auto использует выбранный API-провайдер. Ключ шифруется Android Keystore и не попадает в обычный файл настроек.",
                12f, Color.rgb(140, 150, 166)
            ), margin(top = 10))
        }, margin(bottom = 14))

        page.addView(card().apply {
            addView(label("4. ЗАПУСК NYX", 12f, Color.rgb(115, 224, 188), true))
            addView(label(
                "Для плавающего виджета требуется разрешение на отображение поверх окон. Управление экраном через Accessibility необязательно и запрашивается только для действий внутри телефона.",
                14f, Color.rgb(183, 191, 205)
            ), margin(top = 10, bottom = 14))
            addView(actionButton("ЗАПУСТИТЬ ПЛАВАЮЩУЮ NYX") { startOverlay() })
            addView(actionButton("Остановить виджет", secondary = true) {
                stopService(Intent(this@MainActivity, NyxOverlayService::class.java))
                toast("Виджет остановлен")
                refreshPermissions()
            }, margin(top = 9))
        }, margin(bottom = 14))

        page.addView(label(
            "Nyx использует Android Accessibility API только после твоего явного включения. Некоторые защищённые экраны, системные диалоги и настройки Android недоступны для автоматического управления — их нужно подтверждать вручную.",
            12f, Color.rgb(135, 145, 160)
        ))

        setContentView(scroll)
        noApiMode.onItemSelectedListener = object : android.widget.AdapterView.OnItemSelectedListener {
            override fun onNothingSelected(parent: android.widget.AdapterView<*>?) = Unit
            override fun onItemSelected(parent: android.widget.AdapterView<*>?, view: View?, position: Int, id: Long) {
                updateNoApiStatus()
            }
        }
        noApiSite.onItemSelectedListener = object : android.widget.AdapterView.OnItemSelectedListener {
            override fun onNothingSelected(parent: android.widget.AdapterView<*>?) = Unit
            override fun onItemSelected(parent: android.widget.AdapterView<*>?, view: View?, position: Int, id: Long) {
                updateNoApiStatus()
            }
        }
        provider.onItemSelectedListener = object : android.widget.AdapterView.OnItemSelectedListener {
            override fun onNothingSelected(parent: android.widget.AdapterView<*>?) = Unit
            override fun onItemSelected(parent: android.widget.AdapterView<*>?, view: View?, position: Int, id: Long) {
                val selected = providers[position]
                if (providerInitialized && selected != lastProvider) {
                    applyProviderDefaults(selected, onlyIfBlank = false)
                }
                lastProvider = selected
                providerInitialized = true
            }
        }
    }

    private fun loadSettings() {
        val prefs = prefs()
        val selected = prefs.getString("provider", "Gemini") ?: "Gemini"
        provider.setSelection(providers.indexOf(selected).coerceAtLeast(0))
        endpoint.setText(prefs.getString("endpoint", "https://generativelanguage.googleapis.com/v1beta/openai"))
        model.setText(prefs.getString("model", "gemini-2.5-flash"))
        apiKey.setText("")
        val mode = prefs.getString("no_api_mode", "auto")?.lowercase() ?: "auto"
        noApiMode.setSelection(when (mode) { "on" -> 1; "off" -> 2; else -> 0 })
        val site = prefs.getString("no_api_site", "DeepSeek") ?: "DeepSeek"
        noApiSite.setSelection(playgrounds.indexOf(site).coerceAtLeast(0))
        applyProviderDefaults(selected, onlyIfBlank = true)
        updateNoApiStatus()
    }

    private fun applyProviderDefaults(name: String, onlyIfBlank: Boolean) {
        val currentEndpoint = endpoint.text.toString().trim()
        val currentModel = model.text.toString().trim()
        val defaults = when (name) {
            "OpenAI" -> "https://api.openai.com/v1" to "gpt-4o"
            "Grok" -> "https://api.x.ai/v1" to "grok-4-1-fast-reasoning"
            "OpenRouter" -> "https://openrouter.ai/api/v1" to "anthropic/claude-haiku-4.5"
            else -> "https://generativelanguage.googleapis.com/v1beta/openai" to "gemini-2.5-flash"
        }
        if (!onlyIfBlank || currentEndpoint.isBlank()) endpoint.setText(defaults.first)
        if (!onlyIfBlank || currentModel.isBlank()) model.setText(defaults.second)
    }

    private fun saveSettings() {
        val base = endpoint.text.toString().trim().trimEnd('/')
        val modelName = model.text.toString().trim()
        val key = apiKey.text.toString().trim()
        if (!base.startsWith("https://")) {
            toast("API endpoint должен начинаться с https://")
            return
        }
        if (modelName.isBlank()) {
            toast("Укажи название модели")
            return
        }
        try {
            if (key.isNotEmpty()) NyxSecretStore.save(this, key)
            prefs().edit()
                .putString("provider", providers[provider.selectedItemPosition])
                .putString("endpoint", base)
                .putString("model", modelName)
                .putString("no_api_mode", listOf("auto", "on", "off")[noApiMode.selectedItemPosition.coerceIn(0, 2)])
                .putString("no_api_site", playgrounds[noApiSite.selectedItemPosition.coerceIn(0, 2)])
                .apply()
            apiKey.setText("")
            val existingKey = NyxSecretStore.load(this)
            updateNoApiStatus()
            toast(if (key.isEmpty()) {
                if (existingKey.isNullOrBlank()) "Настройки сохранены. No API автоматически активен."
                else "Настройки сохранены. Существующий ключ не изменён."
            } else "Настройки и ключ сохранены. Auto переключится на API.")
        } catch (error: Exception) {
            toast("Не удалось сохранить ключ: ${error.message ?: "ошибка Keystore"}")
        }
    }

    private fun saveNoApiSettings() {
        prefs().edit()
            .putString("no_api_mode", listOf("auto", "on", "off")[noApiMode.selectedItemPosition.coerceIn(0, 2)])
            .putString("no_api_site", playgrounds[noApiSite.selectedItemPosition.coerceIn(0, 2)])
            .apply()
        updateNoApiStatus()
        toast("Режим No API сохранён")
    }

    private fun updateNoApiStatus() {
        if (!::noApiStatus.isInitialized || !::noApiMode.isInitialized) return
        val mode = listOf("Auto", "On", "Off")[noApiMode.selectedItemPosition.coerceIn(0, 2)]
        val hasKey = !NyxSecretStore.load(this).isNullOrBlank()
        noApiStatus.text = when (mode) {
            "On" -> "Сейчас: принудительно используется браузерный playground."
            "Off" -> if (hasKey) "Сейчас: используется API-провайдер." else "Сейчас: API-ключ не сохранён — AI-запросы не заработают, пока не добавишь ключ или не включишь Auto."
            else -> if (hasKey) "Сейчас: найден API-ключ — используется API." else "Сейчас: API-ключей нет — Nyx автоматически использует браузер."
        }
    }

    private fun startOverlay() {
        if (!Settings.canDrawOverlays(this)) {
            toast("Сначала разреши отображение поверх окон")
            startActivity(Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION, Uri.parse("package:$packageName")))
            return
        }
        val intent = Intent(this, NyxOverlayService::class.java)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) startForegroundService(intent) else startService(intent)
        toast("Nyx запускается поверх приложений")
    }

    private fun refreshPermissions() {
        val enabled = Settings.Secure.getString(contentResolver, Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES).orEmpty()
        val accessibilityOn = enabled.split(':').any { it.contains(packageName, ignoreCase = true) && it.contains("NyxAccessibilityService") }
        val overlayOn = Settings.canDrawOverlays(this)
        permissionsStatus.text = "Accessibility: ${if (accessibilityOn) "ВКЛЮЧЁН" else "НЕ ВКЛЮЧЁН"}\nОверлей: ${if (overlayOn) "РАЗРЕШЁН" else "НЕТ РАЗРЕШЕНИЯ"}"
        permissionsStatus.setTextColor(if (accessibilityOn && overlayOn) Color.rgb(115, 224, 188) else Color.rgb(255, 195, 115))
    }

    override fun onResume() {
        super.onResume()
        if (::permissionsStatus.isInitialized) refreshPermissions()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        focusApiKeyIfRequested()
    }

    private fun focusApiKeyIfRequested() {
        if (intent?.getBooleanExtra("focus_api_key", false) != true || !::apiKey.isInitialized) return
        apiKey.post {
            apiKey.requestFocus()
            val keyboard = getSystemService(INPUT_METHOD_SERVICE) as android.view.inputmethod.InputMethodManager
            keyboard.showSoftInput(apiKey, android.view.inputmethod.InputMethodManager.SHOW_IMPLICIT)
        }
    }

    private fun prefs() = getSharedPreferences("nyx_android_settings", MODE_PRIVATE)

    private fun card(): LinearLayout = LinearLayout(this).apply {
        orientation = LinearLayout.VERTICAL
        setPadding(dp(17), dp(17), dp(17), dp(17))
        background = GradientDrawable(
            GradientDrawable.Orientation.TL_BR,
            intArrayOf(Color.argb(226, 36, 51, 72), Color.argb(205, 17, 26, 42))
        ).apply {
            cornerRadius = dp(22).toFloat()
            setStroke(dp(1), Color.argb(72, 220, 237, 255))
        }
        elevation = dp(5).toFloat()
    }

    private fun label(textValue: String, size: Float, color: Int, bold: Boolean = false) =
        TextView(this).apply {
            text = textValue
            textSize = size
            setTextColor(color)
            if (bold) setTypeface(typeface, Typeface.BOLD)
            setLineSpacing(dp(3).toFloat(), 1f)
        }

    private fun input(hintValue: String, password: Boolean = false) = EditText(this).apply {
        hint = hintValue
        textSize = 14f
        setTextColor(Color.WHITE)
        setHintTextColor(Color.rgb(115, 125, 140))
        setPadding(dp(12), dp(10), dp(12), dp(10))
        background = glassInput()
        if (password) inputType = android.text.InputType.TYPE_CLASS_TEXT or android.text.InputType.TYPE_TEXT_VARIATION_PASSWORD
        setSingleLine(true)
    }

    private fun actionButton(title: String, secondary: Boolean = false, onClick: () -> Unit) =
        Button(this).apply {
            text = title
            textSize = 13f
            isAllCaps = false
            setTextColor(if (secondary) Color.rgb(205, 215, 228) else Color.rgb(8, 18, 19))
            background = if (secondary) glassInput() else GradientDrawable(
                GradientDrawable.Orientation.LEFT_RIGHT,
                intArrayOf(Color.rgb(119, 234, 205), Color.rgb(105, 190, 235))
            ).apply {
                cornerRadius = dp(14).toFloat()
                setStroke(dp(1), Color.argb(90, 229, 255, 255))
            }
            setOnClickListener { onClick() }
        }

    private fun glassInput() = GradientDrawable(
        GradientDrawable.Orientation.TL_BR,
        intArrayOf(Color.argb(145, 52, 67, 91), Color.argb(112, 23, 35, 54))
    ).apply {
        cornerRadius = dp(13).toFloat()
        setStroke(dp(1), Color.argb(62, 221, 238, 255))
    }

    private fun rounded(color: Int, radiusDp: Int) = GradientDrawable().apply {
        setColor(color)
        cornerRadius = dp(radiusDp).toFloat()
    }

    private fun margin(top: Int = 0, bottom: Int = 0) = LinearLayout.LayoutParams(
        ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
    ).apply {
        topMargin = dp(top)
        bottomMargin = dp(bottom)
    }

    private fun matchWrap() = LinearLayout.LayoutParams(
        ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
    )

    private fun dp(value: Int) = (value * resources.displayMetrics.density).toInt()
    private fun toast(value: String) = Toast.makeText(this, value, Toast.LENGTH_LONG).show()
}
