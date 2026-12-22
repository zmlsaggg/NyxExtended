package com.zmlsaggg.nyx

import android.accessibilityservice.AccessibilityService
import android.view.accessibility.AccessibilityEvent

/**
 * Android-side bridge boundary. Keep this platform-specific: do not load the Windows
 * Rust/Direct3D HUD or Win32 automation modules in the Android process.
 */
class NyxAccessibilityService : AccessibilityService() {
    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        // TODO(android-port): expose a permission-scoped UI tree to the shared agent protocol.
    }

    override fun onInterrupt() = Unit
}
