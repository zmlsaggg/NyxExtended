# Nyx for Android

Nyx Android is a **native Android assistant client**, not an APK wrapper around the Windows executable. It runs as a movable floating widget over other apps and uses Android's own accessibility APIs to interact with the current screen.

## What works in this preview

- Native Android launcher app and permission onboarding.
- Floating Nyx orb above other applications. Drag the orb to move it; tap to open the command panel.
- Provider-backed natural-language command planning through OpenAI-compatible HTTPS chat-completions endpoints: Gemini, OpenAI, Grok and OpenRouter presets, with editable endpoint and model.
- API key encryption at rest using an AES key held by Android Keystore.
- Accessibility screen text inspection on request, not continuous screen recording.
- System navigation actions: Back, Home, Recents, Notifications and Quick Settings.
- Opening installed apps by their launcher label and jumping directly to common Android settings (Wi-Fi, Bluetooth, display, sound, battery, apps, notifications, location and Accessibility).
- Clicking accessible controls by visible label, entering text into the currently focused editable field, scrolling and swiping.
- Persistent foreground notification with an obvious stop/close control.

## Install / setup

1. Download the Nyx-Android-preview-debug artifact from the latest successful [Android APK workflow](https://github.com/zmlsaggg/NyxExtended/actions/workflows/android-debug.yml). The APK is debug-signed for preview/sideloading.
2. Install the APK. Android may ask you to allow installation from the browser or file manager that opened it.
3. Open Nyx and choose a provider. Enter the provider's API key, then save. The key is encrypted with Android Keystore; it is not included in the APK or normal preferences.
4. Tap **Enable screen control** and enable **Nyx — управление Android** in Android Accessibility settings.
5. Tap **Allow display over other apps** and grant the overlay permission.
6. Start the floating Nyx orb. Open it and type a command, for example:
   - Открой YouTube
   - Открой настройки Wi-Fi
   - Открой быстрые настройки
   - Найди кнопку Поиск и введи коты
   - Прокрути вниз
   - Нажми Bluetooth

The AI provider is called directly from the phone over HTTPS. The visible accessibility text tree is included with the request so the model can identify controls on the active screen.

## Android boundaries

Nyx does not have root access and does not silently grant itself privileged permissions. Android remains in control of permission dialogs, protected screens and restricted settings. To protect the user, Nyx will not automatically activate controls whose labels indicate deleting data, sending/submitting, purchasing/paying, uninstalling, granting permissions or factory reset. Review those actions yourself.

The current preview does **not** stream screenshots/video, run Gemini Live/OpenAI Realtime speech, automate games or bypass protected Android dialogs. It uses accessibility text and the provider API. A future MediaProjection feature would require a separate Android system-consent prompt.

## Build locally

Requires JDK 17, Android SDK 35 and Gradle 8.10.2:

```bash
cd android
gradle --no-daemon :app:assembleDebug
```

APK output:

android/app/build/outputs/apk/debug/app-debug.apk

The GitHub Actions workflow builds this APK on Android-module changes and uploads it as an artifact.
