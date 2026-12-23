package com.zmlsaggg.nyx

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.GestureDescription
import android.content.Intent
import android.graphics.Path
import android.os.Bundle
import android.os.Build
import android.provider.Settings
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo
import android.content.pm.PackageManager

/**
 * User-enabled bridge into Android's accessibility layer.
 * It only executes the small, explicit action vocabulary requested by Nyx.
 */
class NyxAccessibilityService : AccessibilityService() {
    @Volatile private var lastExternalPackage: String? = null

    override fun onServiceConnected() {
        super.onServiceConnected()
        instance = this
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        if (event == null) return
        // Keep only the last foreground app package so a browser playground can return to
        // the app the user was working in. No text, view hierarchy or event payload is stored.
        if (event.eventType == AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED ||
            event.eventType == AccessibilityEvent.TYPE_WINDOWS_CHANGED
        ) {
            val name = event.packageName?.toString().orEmpty()
            if (name.isNotBlank() && name != packageName &&
                !name.startsWith("com.android.systemui")
            ) {
                lastExternalPackage = name
            }
        }
    }

    private fun isBrowserPackage(name: String): Boolean {
        val value = name.lowercase()
        return listOf(
            "chrome", "firefox", "edge", "opera", "brave", "vivaldi",
            "samsung.internet", "browser", "duckduckgo"
        ).any(value::contains)
    }

    fun currentExternalPackage(): String? {
        val current = rootInActiveWindow?.packageName?.toString().orEmpty()
        if (current.isNotBlank() && current != packageName &&
            !current.startsWith("com.android.systemui")
        ) {
            lastExternalPackage = current
        }
        return lastExternalPackage
    }

    fun bringToFront(targetPackage: String): Boolean {
        if (targetPackage.isBlank() || targetPackage == packageName) return false
        val launch = packageManager.getLaunchIntentForPackage(targetPackage) ?: return false
        return try {
            launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP)
            startActivity(launch)
            true
        } catch (_: Exception) { false }
    }

    override fun onInterrupt() = Unit

    override fun onDestroy() {
        if (instance === this) instance = null
        super.onDestroy()
    }

    fun readVisibleScreen(maxChars: Int = 6500): String {
        val root = rootInActiveWindow ?: return "No accessible active window."
        val output = StringBuilder()
        val queue = ArrayDeque<AccessibilityNodeInfo>()
        queue.add(root)
        var visited = 0
        while (queue.isNotEmpty() && visited < 180 && output.length < maxChars) {
            val node = queue.removeFirst()
            visited++
            val text = node.text?.toString()?.trim().orEmpty()
            val description = node.contentDescription?.toString()?.trim().orEmpty()
            val hint = if (Build.VERSION.SDK_INT >= 26) node.hintText?.toString()?.trim().orEmpty() else ""
            val viewId = node.viewIdResourceName.orEmpty()
            if (text.isNotBlank() || description.isNotBlank() || hint.isNotBlank()) {
                output.append("- ")
                if (text.isNotBlank()) output.append(text)
                if (description.isNotBlank() && description != text) output.append(" [").append(description).append("]")
                if (hint.isNotBlank() && hint != text && hint != description) output.append(" (").append(hint).append(")")
                if (node.isClickable) output.append(" {clickable}")
                if (node.isEditable) output.append(" {editable}")
                if (viewId.isNotBlank()) output.append(" #").append(viewId)
                output.append('\n')
            }
            for (index in 0 until node.childCount) {
                node.getChild(index)?.let(queue::addLast)
            }
        }
        return output.toString().take(maxChars).ifBlank { "The active screen exposes no readable text." }
    }


    private fun browserFieldLabel(node: AccessibilityNodeInfo): String {
        val hint = if (Build.VERSION.SDK_INT >= 26) node.hintText?.toString().orEmpty() else ""
        return listOf(
            node.text?.toString().orEmpty(),
            node.contentDescription?.toString().orEmpty(),
            hint,
            node.viewIdResourceName.orEmpty()
        ).joinToString(" ").lowercase()
    }

    private fun findBrowserComposer(): AccessibilityNodeInfo? {
        val root = rootInActiveWindow ?: return null
        val queue = ArrayDeque<AccessibilityNodeInfo>()
        queue.add(root)
        val candidates = mutableListOf<Pair<Int, AccessibilityNodeInfo>>()
        var visited = 0
        while (queue.isNotEmpty() && visited < 300) {
            val node = queue.removeFirst()
            visited++
            if (node.isEditable && !node.isPassword && node.isEnabled) {
                val label = browserFieldLabel(node)
                if (!listOf("password", "email", "username", "address", "url", "passcode").any(label::contains)) {
                    var score = 0
                    for (word in listOf("message", "ask", "prompt", "chat", "search", "question")) {
                        if (label.contains(word)) score += 4
                    }
                    val id = node.viewIdResourceName.orEmpty().lowercase()
                    if (id.contains("input") || id.contains("composer") || id.contains("message")) score += 2
                    if (node.className?.toString()?.contains("EditText", true) == true) score++
                    candidates.add(score to node)
                }
            }
            for (index in 0 until node.childCount) node.getChild(index)?.let(queue::addLast)
        }
        if (candidates.isEmpty()) return null
        candidates.sortByDescending { it.first }
        // Never type into an unlabeled login/omnibox field just because it is the only EditText.
        if (candidates[0].first < 2) return null
        return candidates[0].second
    }

    fun hasBrowserComposer(): Boolean = findBrowserComposer() != null

    /** Fill and submit only through visible controls on the public playground page. */
    fun sendToBrowserComposer(message: String): Boolean {
        val composer = findBrowserComposer() ?: return false
        composer.performAction(AccessibilityNodeInfo.ACTION_FOCUS)
        composer.performAction(AccessibilityNodeInfo.ACTION_CLICK)
        val args = Bundle().apply {
            putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, message)
        }
        if (!composer.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)) return false
        Thread.sleep(250L)

        val root = rootInActiveWindow ?: return false
        val queue = ArrayDeque<AccessibilityNodeInfo>()
        queue.add(root)
        var visited = 0
        while (queue.isNotEmpty() && visited < 300) {
            val node = queue.removeFirst()
            visited++
            val label = browserFieldLabel(node)
            val sendLabel = listOf("send", "send message", "send prompt", "submit", "отправить", "послать")
                .any(label::contains)
            if (sendLabel && node.isEnabled) {
                var clickable: AccessibilityNodeInfo? = node
                var depth = 0
                while (clickable != null && !clickable.isClickable && depth < 5) {
                    clickable = clickable.parent
                    depth++
                }
                if (clickable?.performAction(AccessibilityNodeInfo.ACTION_CLICK) == true) return true
            }
            for (index in 0 until node.childCount) node.getChild(index)?.let(queue::addLast)
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            return composer.performAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER.id)
        }
        return false
    }

    fun global(action: String): Boolean {
        val code = when (action) {
            "back" -> GLOBAL_ACTION_BACK
            "home" -> GLOBAL_ACTION_HOME
            "recents" -> GLOBAL_ACTION_RECENTS
            "notifications" -> GLOBAL_ACTION_NOTIFICATIONS
            "quick_settings" -> GLOBAL_ACTION_QUICK_SETTINGS
            else -> return false
        }
        return performGlobalAction(code)
    }

    fun tapText(query: String): Boolean {
        val root = rootInActiveWindow ?: return false
        val normalized = query.trim().lowercase()
        if (normalized.isEmpty()) return false
        val queue = ArrayDeque<AccessibilityNodeInfo>()
        queue.add(root)
        var visited = 0
        while (queue.isNotEmpty() && visited < 220) {
            val node = queue.removeFirst()
            visited++
            val text = node.text?.toString()?.trim()?.lowercase().orEmpty()
            val desc = node.contentDescription?.toString()?.trim()?.lowercase().orEmpty()
            if (text == normalized || desc == normalized || text.contains(normalized) || desc.contains(normalized)) {
                var clickable: AccessibilityNodeInfo? = node
                var depth = 0
                while (clickable != null && !clickable.isClickable && depth < 5) {
                    clickable = clickable.parent
                    depth++
                }
                if (clickable?.performAction(AccessibilityNodeInfo.ACTION_CLICK) == true) return true
            }
            for (index in 0 until node.childCount) node.getChild(index)?.let(queue::addLast)
        }
        return false
    }

    fun typeIntoFocusedField(value: String): Boolean {
        val root = rootInActiveWindow ?: return false
        val queue = ArrayDeque<AccessibilityNodeInfo>()
        queue.add(root)
        var visited = 0
        while (queue.isNotEmpty() && visited < 220) {
            val node = queue.removeFirst()
            visited++
            if (node.isEditable && (node.isFocused || node.isAccessibilityFocused)) {
                val args = Bundle().apply {
                    putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, value)
                }
                return node.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)
            }
            for (index in 0 until node.childCount) node.getChild(index)?.let(queue::addLast)
        }
        return false
    }

    fun scroll(direction: String): Boolean {
        val root = rootInActiveWindow ?: return false
        val action = when (direction) {
            "down" -> AccessibilityNodeInfo.ACTION_SCROLL_FORWARD
            "up" -> AccessibilityNodeInfo.ACTION_SCROLL_BACKWARD
            else -> return false
        }
        val queue = ArrayDeque<AccessibilityNodeInfo>()
        queue.add(root)
        var visited = 0
        while (queue.isNotEmpty() && visited < 220) {
            val node = queue.removeFirst()
            visited++
            if (node.isScrollable && node.performAction(action)) return true
            for (index in 0 until node.childCount) node.getChild(index)?.let(queue::addLast)
        }
        return false
    }

    fun swipe(direction: String): Boolean {
        val metrics = resources.displayMetrics
        val width = metrics.widthPixels.toFloat()
        val height = metrics.heightPixels.toFloat()
        val centerX = width * 0.5f
        val centerY = height * 0.55f
        val path = Path()
        when (direction) {
            "up" -> { path.moveTo(centerX, height * 0.78f); path.lineTo(centerX, height * 0.28f) }
            "down" -> { path.moveTo(centerX, height * 0.28f); path.lineTo(centerX, height * 0.78f) }
            "left" -> { path.moveTo(width * 0.82f, centerY); path.lineTo(width * 0.18f, centerY) }
            "right" -> { path.moveTo(width * 0.18f, centerY); path.lineTo(width * 0.82f, centerY) }
            else -> return false
        }
        val gesture = GestureDescription.Builder()
            .addStroke(GestureDescription.StrokeDescription(path, 0, 360))
            .build()
        return dispatchGesture(gesture, null, null)
    }

    fun openSetting(query: String): Boolean {
        val value = query.lowercase()
        val action = when {
            value.contains("wifi") || value.contains("wi-fi") || value.contains("вайф") || value.contains("интернет") ->
                Settings.ACTION_WIFI_SETTINGS
            value.contains("bluetooth") || value.contains("блютуз") ->
                Settings.ACTION_BLUETOOTH_SETTINGS
            value.contains("display") || value.contains("экран") || value.contains("дисплей") ->
                Settings.ACTION_DISPLAY_SETTINGS
            value.contains("sound") || value.contains("звук") || value.contains("громк") ->
                Settings.ACTION_SOUND_SETTINGS
            value.contains("battery") || value.contains("батар") || value.contains("энерг") ->
                Settings.ACTION_BATTERY_SAVER_SETTINGS
            value.contains("apps") || value.contains("приложен") ->
                Settings.ACTION_APPLICATION_SETTINGS
            value.contains("notification") || value.contains("уведомлен") ->
                Settings.ACTION_APP_NOTIFICATION_SETTINGS
            value.contains("location") || value.contains("геолокац") ->
                Settings.ACTION_LOCATION_SOURCE_SETTINGS
            value.contains("accessibility") || value.contains("спец") ->
                Settings.ACTION_ACCESSIBILITY_SETTINGS
            else -> Settings.ACTION_SETTINGS
        }
        return try {
            val intent = Intent(action).apply {
                if (action == Settings.ACTION_APP_NOTIFICATION_SETTINGS) {
                    putExtra("android.provider.extra.APP_PACKAGE", packageName)
                }
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            startActivity(intent)
            true
        } catch (_: Exception) { false }
    }

    fun launchApp(query: String): Boolean {
        val cleaned = query.trim()
        if (cleaned.isEmpty()) return false
        if (cleaned.equals("settings", true) || cleaned.equals("настройки", true)) {
            return try {
                startActivity(Intent(Settings.ACTION_SETTINGS).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                true
            } catch (_: Exception) { false }
        }
        val launcher = Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER)
        val activities = try {
            packageManager.queryIntentActivities(launcher, PackageManager.MATCH_ALL)
        } catch (_: Exception) {
            packageManager.queryIntentActivities(launcher, 0)
        }
        val match = activities.firstOrNull {
            it.loadLabel(packageManager).toString().contains(cleaned, ignoreCase = true) ||
                it.activityInfo.packageName.contains(cleaned, ignoreCase = true)
        } ?: return false
        val launchIntent = packageManager.getLaunchIntentForPackage(match.activityInfo.packageName) ?: return false
        return try {
            startActivity(launchIntent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            true
        } catch (_: Exception) { false }
    }

    companion object {
        @Volatile
        var instance: NyxAccessibilityService? = null
            private set
    }
}
