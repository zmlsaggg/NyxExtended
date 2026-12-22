# Nyx Android port (scaffold)

This is the start of a **separate Android client**, not an Android build of the Windows executable.
The Windows HUD uses Win32, Direct3D and Windows UI Automation and cannot be packaged as an APK.

## Current scaffold

- Gradle Android application module with a debug APK target.
- Explicit Accessibility Service opt-in for reading UI controls and performing gestures.
- Overlay permission entry point for a future movable Nyx orb.
- A platform boundary that keeps Android-specific capture, accessibility and overlay code out of the Windows Rust app.

## Port architecture

1. **Android UI shell:** onboarding, provider/key settings, permissions and task input.
2. **Screen capture:** MediaProjection with the system consent dialog; capture only while the user has an active session.
3. **Actions:** AccessibilityService for semantic controls, text entry and gestures; coordinate taps only when semantic controls are unavailable.
4. **Widget:** TYPE_APPLICATION_OVERLAY, user-controlled lock, drag and resize, with a persistent Stop affordance.
5. **Agent transport:** reuse the provider-neutral tool/message protocol where possible. Gemini/OpenAI/Grok API brains receive ordinary screenshots; Live audio remains a separate capability.
6. **Secrets:** Android Keystore-backed encrypted storage. Never reuse Windows Credential Manager or write API keys into plain settings.
7. **Safety:** Android permission prompts remain authoritative; Stop must cancel the active request and release capture.

## Build

Open the `android/` directory in Android Studio with JDK 17 and Android SDK 35, or run:

```bash
gradle :app:assembleDebug
```

The current APK is only a buildable shell: it does **not** yet capture the screen, execute actions, connect to providers or display the production Nyx orb. Those are the next port milestones.
