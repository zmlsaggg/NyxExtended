package com.zmlsaggg.nyx

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

data class NyxAction(val type: String, val value: String = "")
data class NyxAgentResponse(val reply: String, val actions: List<NyxAction>)

object NyxSecretStore {
    private const val PREFS = "nyx_android_secret"
    private const val KEY_ALIAS = "nyx_android_api_key_v1"

    fun save(context: Context, value: String) {
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, secretKey())
        val encrypted = cipher.doFinal(value.toByteArray(Charsets.UTF_8))
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
            .putString("iv", Base64.encodeToString(cipher.iv, Base64.NO_WRAP))
            .putString("ciphertext", Base64.encodeToString(encrypted, Base64.NO_WRAP))
            .apply()
    }

    fun load(context: Context): String? {
        val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        val ivText = prefs.getString("iv", null) ?: return null
        val cipherText = prefs.getString("ciphertext", null) ?: return null
        return try {
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(
                Cipher.DECRYPT_MODE,
                secretKey(),
                GCMParameterSpec(128, Base64.decode(ivText, Base64.NO_WRAP))
            )
            String(cipher.doFinal(Base64.decode(cipherText, Base64.NO_WRAP)), Charsets.UTF_8)
        } catch (_: Exception) {
            null
        }
    }

    private fun secretKey(): SecretKey {
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        val existing = store.getKey(KEY_ALIAS, null)
        if (existing is SecretKey) return existing
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        generator.init(
            KeyGenParameterSpec.Builder(
                KEY_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT
            )
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setRandomizedEncryptionRequired(true)
                .build()
        )
        return generator.generateKey()
    }
}

object AndroidAgentClient {
    private const val SYSTEM_PROMPT = """
You are Nyx, an Android device assistant. You receive a user's request and a compact accessibility text tree from the currently visible Android screen.
Return ONLY valid JSON, with this schema:
{"reply":"brief Russian response","actions":[{"type":"back|home|recents|notifications|quick_settings|open_app|open_setting|tap_text|type_text|scroll_up|scroll_down|swipe_up|swipe_down|swipe_left|swipe_right","value":"optional text"}]}
Rules:
- Use at most 3 actions and only the listed action types.
- Use the screen tree to find visible controls. Prefer tap_text with the exact visible label for buttons and settings.
- If android_accessibility_enabled is false, do not claim to see the screen or control the phone, and do not return device actions. You can still answer normal questions. If the request requires device control, explain that the user can enable Nyx in Android Accessibility settings and try again.
- For opening an app, use open_app with its displayed app name.
- type_text enters text only into the currently focused editable field; never submit a form on its own.
- Do not click or activate controls for payments, purchases, sending messages/emails, deleting data, uninstalling, permissions, security, account changes, or factory reset. Explain that the user must review and confirm those manually.
- Do not claim an action succeeded unless it is in the actions array and the app reports success.
- Android restricts some protected settings and system screens. When blocked, explain the limitation and guide the user to the relevant system page.
- Keep the reply brief. Interpret Russian and English commands.
"""

    fun ask(context: Context, prompt: String, visibleScreen: String, accessibilityAvailable: Boolean = true): NyxAgentResponse {
        val prefs = context.getSharedPreferences("nyx_android_settings", Context.MODE_PRIVATE)
        val endpoint = (prefs.getString("endpoint", "https://generativelanguage.googleapis.com/v1beta/openai") ?: "")
            .trim().trimEnd('/')
        val model = (prefs.getString("model", "gemini-2.5-flash") ?: "").trim()
        val apiKey = NyxSecretStore.load(context)?.takeIf { it.isNotBlank() }
            ?: throw IllegalStateException("Сначала сохрани API key в настройках Nyx.")
        require(endpoint.startsWith("https://")) { "Разрешены только HTTPS API endpoints." }
        require(model.isNotBlank()) { "Не указана модель AI." }

        val urlText = if (endpoint.endsWith("/chat/completions")) endpoint else "$endpoint/chat/completions"
        val connection = (URL(urlText).openConnection() as HttpURLConnection).apply {
            requestMethod = "POST"
            connectTimeout = 15_000
            readTimeout = 55_000
            doOutput = true
            setRequestProperty("Authorization", "Bearer $apiKey")
            setRequestProperty("Content-Type", "application/json; charset=utf-8")
            setRequestProperty("Accept", "application/json")
        }
        try {
            val userPayload = JSONObject()
                .put("request", prompt)
                .put("visible_android_screen", visibleScreen.take(6500))
                .put("android_accessibility_enabled", accessibilityAvailable)
            val messages = JSONArray()
                .put(JSONObject().put("role", "system").put("content", SYSTEM_PROMPT.trimIndent()))
                .put(JSONObject().put("role", "user").put("content", userPayload.toString()))
            val body = JSONObject()
                .put("model", model)
                .put("temperature", 0.1)
                .put("messages", messages)
            connection.outputStream.use { it.write(body.toString().toByteArray(Charsets.UTF_8)) }

            val status = connection.responseCode
            val stream = if (status in 200..299) connection.inputStream else connection.errorStream
            val responseText = stream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() }.orEmpty()
            if (status !in 200..299) {
                val detail = try { JSONObject(responseText).optString("error", responseText) } catch (_: Exception) { responseText }
                throw IllegalStateException("AI API вернул HTTP $status: ${detail.take(400)}")
            }
            val content = JSONObject(responseText)
                .optJSONArray("choices")?.optJSONObject(0)
                ?.optJSONObject("message")?.optString("content").orEmpty()
            if (content.isBlank()) throw IllegalStateException("Провайдер вернул пустой ответ.")
            return parseResponse(content)
        } finally {
            connection.disconnect()
        }
    }

    private fun parseResponse(raw: String): NyxAgentResponse {
        val start = raw.indexOf('{')
        val end = raw.lastIndexOf('}')
        if (start < 0 || end <= start) throw IllegalStateException("AI вернул ответ не в JSON формате: ${raw.take(180)}")
        val json = JSONObject(raw.substring(start, end + 1))
        val actionArray = json.optJSONArray("actions") ?: JSONArray()
        val actions = ArrayList<NyxAction>()
        val allowed = setOf(
            "back", "home", "recents", "notifications", "quick_settings",
            "open_app", "open_setting", "tap_text", "type_text",
            "scroll_up", "scroll_down", "swipe_up", "swipe_down", "swipe_left", "swipe_right"
        )
        for (index in 0 until minOf(actionArray.length(), 3)) {
            val item = actionArray.optJSONObject(index) ?: continue
            val type = item.optString("type")
            if (type !in allowed) continue
            val value = item.optString("value")
            actions.add(NyxAction(type, value))
        }
        return NyxAgentResponse(json.optString("reply", "Готово."), actions)
    }
}
