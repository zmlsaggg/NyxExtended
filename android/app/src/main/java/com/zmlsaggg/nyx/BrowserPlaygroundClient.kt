package com.zmlsaggg.nyx

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.SystemClock
import org.json.JSONArray
import org.json.JSONObject

/**
 * Experimental browser-backed model transport.
 * Uses only the visible public playground UI in a normal browser session.
 * It does not call private endpoints, inspect cookies, extract session tokens, or evade quotas.
 */
object BrowserPlaygroundClient {
    private val sites = mapOf(
        "DeepSeek" to "https://chat.deepseek.com/",
        "Qwen" to "https://chat.qwen.ai/",
        "Google AI Mode" to "https://www.google.com/search?udm=50"
    )

    fun isEnabled(context: Context): Boolean {
        val prefs = context.getSharedPreferences("nyx_android_settings", Context.MODE_PRIVATE)
        return when ((prefs.getString("no_api_mode", "auto") ?: "auto").lowercase()) {
            "on" -> true
            "off" -> false
            else -> NyxSecretStore.load(context).isNullOrBlank()
        }
    }

    fun selectedSite(context: Context): String {
        val value = context.getSharedPreferences("nyx_android_settings", Context.MODE_PRIVATE)
            .getString("no_api_site", "DeepSeek") ?: "DeepSeek"
        return if (sites.containsKey(value)) value else "DeepSeek"
    }

    fun openSelectedSite(context: Context) = openSite(context, selectedSite(context))

    fun openForRequest(context: Context, bridge: NyxAccessibilityService?): String? {
        val site = selectedSite(context)
        val returnPackage = bridge?.currentExternalPackage()
        openSite(context, site, returnPackage)
        return returnPackage
    }

    private fun isBrowserPackage(name: String): Boolean {
        val value = name.lowercase()
        return listOf(
            "chrome", "firefox", "edge", "opera", "brave", "vivaldi",
            "samsung.internet", "browser", "duckduckgo"
        ).any(value::contains)
    }

    private fun openSite(context: Context, site: String, avoidBrowserPackage: String? = null) {
        val url = sites[site] ?: sites.getValue("DeepSeek")
        val intent = Intent(Intent.ACTION_VIEW, Uri.parse(url)).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        if (!avoidBrowserPackage.isNullOrBlank() && isBrowserPackage(avoidBrowserPackage)) {
            val alternate = context.packageManager.queryIntentActivities(
                intent, android.content.pm.PackageManager.MATCH_ALL
            ).firstOrNull {
                val candidate = it.activityInfo.packageName
                candidate != avoidBrowserPackage && isBrowserPackage(candidate)
            }?.activityInfo?.packageName
            if (alternate == null) {
                throw IllegalStateException(
                    "Ты сейчас работаешь в браузере $avoidBrowserPackage. Для No API нужен второй браузер, " +
                        "чтобы Nyx могла вернуться к исходной вкладке и управлять ею."
                )
            }
            intent.setPackage(alternate)
        }
        try {
            context.startActivity(intent)
        } catch (error: Exception) {
            throw IllegalStateException("Не удалось открыть браузер: ${error.message ?: "нет браузера по умолчанию"}")
        }
    }

    private fun buildPrompt(prompt: String, visibleScreen: String, accessibilityAvailable: Boolean): String = """
        Ты — Nyx, экспериментальный Android-помощник. Пользователь просит ответить на вопрос или выполнить действие на Android.
        Верни СТРОГО один JSON-объект, без Markdown и без текста за пределами JSON:
        {"reply":"короткий ответ по-русски","actions":[{"type":"back|home|recents|notifications|quick_settings|open_app|open_setting|tap_text|type_text|scroll_up|scroll_down|swipe_up|swipe_down|swipe_left|swipe_right","value":"необязательное значение"}],"done":false}
        Обязательно добавляй boolean поле done (true/false); это позволяет Nyx отличать новый ответ от примера JSON в самом запросе.
        Правила:
        - Максимум 3 действия. Используй только перечисленные типы.
        - Для tap_text используй точные названия видимых элементов из дерева экрана.
        - Для type_text вводи только то, что явно попросил пользователь; никогда не выдумывай личные данные.
        - Не совершай покупки, платежи, отправку сообщений/писем, публикацию, удаление данных, смену пароля, изменение аккаунта или выдачу разрешений. В таких случаях объясни, что пользователь должен подтвердить это вручную.
        - Не утверждай, что действие выполнено, пока оно не находится в массиве actions и приложение не сообщило об успехе.
        - Если android_accessibility_enabled=false, не заявляй, что видишь экран или управляешь устройством, и не возвращай действий.
        - Если пользователь задал обычный вопрос, ответь в reply и верни пустой actions.
        - Сохраняй русский язык, если пользователь не обратился на другом языке.

        Запрос пользователя:
        $prompt

        Доступность Accessibility: $accessibilityAvailable
        Видимый экран Android:
        ${sanitizeScreen(visibleScreen).take(6500)}
    """.trimIndent()

    private fun sanitizeScreen(text: String): String {
        val sensitive = listOf(
            "password", "passcode", "one-time code", "verification code", "otp",
            "api key", "bearer", "access token", "refresh token", "secret",
            "credit card", "card number", "cvv", "cvc",
            "парол", "код подтверж", "ключ api", "токен", "секрет", "номер карты", "пин-код"
        )
        val email = Regex("""(?i)\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b""")
        val longNumber = Regex("""(?<!\d)(?:\d[ -]?){13,19}(?!\d)""")
        return text.lines()
            .filterNot { line -> sensitive.any { line.contains(it, ignoreCase = true) } }
            .joinToString("\n")
            .replace(email, "[email hidden]")
            .replace(longNumber, "[number hidden]")
    }

    fun ask(
        context: Context,
        prompt: String,
        visibleScreen: String,
        accessibilityAvailable: Boolean,
        status: (String) -> Unit = {},
        browserAlreadyOpened: Boolean = false,
        returnPackageOverride: String? = null
    ): NyxAgentResponse {
        val site = selectedSite(context)
        val bridge = NyxAccessibilityService.instance
        val returnPackage = if (browserAlreadyOpened) returnPackageOverride else bridge?.currentExternalPackage()
        if (!browserAlreadyOpened) {
            status("Открываю $site…")
            openSite(context, site, returnPackage)
        }

        if (!accessibilityAvailable || bridge == null) {
            val clipboard = context.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
            clipboard.setPrimaryClip(ClipData.newPlainText("Nyx request", buildPrompt(prompt, "", false)))
            return NyxAgentResponse(
                "$site открыт в браузере, запрос скопирован в буфер обмена. " +
                    "Чтобы Nyx сама отправляла запросы и читала ответы, включи для неё Accessibility в настройках Android. " +
                    "Пока можешь вставить запрос вручную.",
                emptyList()
            )
        }

        val message = buildPrompt(prompt, visibleScreen, true)
        val composerDeadline = SystemClock.elapsedRealtime() + 75_000L
        var composerReady = false
        var lastStatusAt = 0L
        while (SystemClock.elapsedRealtime() < composerDeadline) {
            if (Thread.currentThread().isInterrupted) throw InterruptedException("Запрос остановлен.")
            val screen = bridge.readVisibleScreen()
            val lower = screen.lowercase()
            if (listOf("captcha", "verify you are human", "sign in", "log in", "войти", "авториза")
                    .any(lower::contains)) {
                if (SystemClock.elapsedRealtime() - lastStatusAt > 5_000L) {
                    status("$site: войди в аккаунт или пройди проверку в браузере…")
                    lastStatusAt = SystemClock.elapsedRealtime()
                }
            }
            if (bridge.hasBrowserComposer()) {
                composerReady = true
                break
            }
            status("Ожидаю поле чата $site…")
            Thread.sleep(1_000L)
        }
        if (!composerReady) {
            throw IllegalStateException(
                "$site не показал доступное поле чата. Возможно, нужен вход/CAPTCHA или сайт изменил интерфейс. " +
                    "Открой сайт вручную и проверь, что чат доступен."
            )
        }

        val before = bridge.readVisibleScreen()
        if (!bridge.sendToBrowserComposer(message)) {
            throw IllegalStateException("Не удалось отправить запрос через видимые элементы $site.")
        }
        status("$site генерирует ответ…")
        val deadline = SystemClock.elapsedRealtime() + 150_000L
        var previous = ""
        var stable = 0
        var screen = before
        val started = SystemClock.elapsedRealtime()
        while (SystemClock.elapsedRealtime() < deadline) {
            if (Thread.currentThread().isInterrupted) throw InterruptedException("Запрос остановлен.")
            screen = bridge.readVisibleScreen()
            val elapsed = SystemClock.elapsedRealtime() - started
            val generating = screen.lowercase().let { text ->
                listOf("stop generating", "stop response", "generating", "thinking", "searching",
                    "остановить генерацию", "думает", "ищет").any(text::contains)
            }
            if (screen != before && screen.length > before.length + 20) {
                if (screen == previous) stable++ else stable = 0
                previous = screen
                if (elapsed >= 10_000L && stable >= 2 && !generating) break
            }
            if (elapsed >= 10_000L && SystemClock.elapsedRealtime() - lastStatusAt > 7_000L) {
                status("$site генерирует ответ…")
                lastStatusAt = SystemClock.elapsedRealtime()
            }
            Thread.sleep(1_500L)
        }
        val responseText = (screen.takeLast(8500) + "\n" + previous.takeLast(8500)).takeLast(12_000)
        val answer = parseResponse(responseText, site)
        if (answer.actions.isNotEmpty() && returnPackage.isNullOrBlank()) {
            return NyxAgentResponse(
                (answer.reply + "\n\nПлан получен, но не удалось определить приложение, в которое нужно вернуться. " +
                    "Ничего не нажимал: вернись в нужное приложение и повтори запрос.").trim(),
                emptyList()
            )
        }
        if (!returnPackage.isNullOrBlank() && !bridge.bringToFront(returnPackage) && answer.actions.isNotEmpty()) {
            return NyxAgentResponse(
                (answer.reply + "\n\nНе удалось вернуть исходное приложение. Действия не выполнялись.").trim(),
                emptyList()
            )
        }
        return answer
    }

    private fun parseResponse(raw: String, site: String): NyxAgentResponse {
        var result: JSONObject? = null
        var cursor = 0
        while (cursor < raw.length) {
            val start = raw.indexOf('{', cursor)
            if (start < 0) break
            var depth = 0
            var inString = false
            var escaped = false
            var foundEnd = -1
            for (index in start until raw.length) {
                val ch = raw[index]
                if (inString) {
                    if (escaped) escaped = false
                    else if (ch == '\\') escaped = true
                    else if (ch == '"') inString = false
                } else {
                    when (ch) {
                        '"' -> inString = true
                        '{' -> depth++
                        '}' -> {
                            depth--
                            if (depth == 0) {
                                foundEnd = index
                                try {
                                    val candidate = JSONObject(raw.substring(start, index + 1))
                                    if ((candidate.has("reply") || candidate.has("actions")) &&
                                        candidate.optString("reply") != "короткий ответ по-русски" &&
                                        candidate.has("done") && !candidate.isNull("done")
                                    ) result = candidate
                                } catch (_: Exception) { }
                                break
                            }
                        }
                    }
                }
            }
            cursor = if (foundEnd >= 0) foundEnd + 1 else start + 1
        }
        val json = result
        if (json == null) {
            val cleaned = raw.lines().map { it.trim() }
                .filter { it.isNotBlank() && !it.contains("NYX", ignoreCase = true) }
                .takeLast(28).joinToString("\n").take(2600)
            return NyxAgentResponse(
                cleaned.ifBlank { "$site не вернул читаемый ответ. Проверь вкладку браузера." },
                emptyList()
            )
        }

        val actionsArray: JSONArray = json.optJSONArray("actions") ?: JSONArray()
        val allowed = setOf(
            "back", "home", "recents", "notifications", "quick_settings",
            "open_app", "open_setting", "tap_text", "type_text",
            "scroll_up", "scroll_down", "swipe_up", "swipe_down", "swipe_left", "swipe_right"
        )
        val actions = ArrayList<NyxAction>()
        for (i in 0 until minOf(actionsArray.length(), 3)) {
            val item = actionsArray.optJSONObject(i) ?: continue
            val type = item.optString("type")
            if (type in allowed) actions.add(NyxAction(type, item.optString("value")))
        }
        return NyxAgentResponse(json.optString("reply", "Готово."), actions)
    }
}
