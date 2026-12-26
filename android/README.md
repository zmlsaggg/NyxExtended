# Nyx for Android

Nyx Android is a **native Android companion** to the Windows client. Its floating HUD follows the PC layout: the animated Nyx orb sits above a single matte prompt pill, with the reply card expanding underneath only when Nyx has something to say. It is not a full-screen menu and does not replace the current app.

## HUD

- OpenGL ES orb renderer ported from the desktop shader: refractive glass rim, chromatic dispersion, moving plasma, 180 morphing particles and animated state forms.
- Seven named animated identities: Nyx, Alice, Cortana, Siri, Alexa, Google Assistant and Bixby. The selected name appears when cycling with the orb arrows. Alice and Siri now use separate, layered animated light designs; Cortana and Google Assistant retain their existing visuals.
- Compact one-line prompt immediately below the orb.
- Tap the orb or the microphone button to start dictation; tap again to finish and submit the recognized phrase.
- A dedicated top grip and the orb itself both drag the complete HUD; its last position is saved across restarts.
- Microphone dictation and send/stop control in the same prompt pill.
- Working/voice/done/error orb states.
- Expandable response card below the input, rather than a separate control menu.
- Skin arrows and settings affordance around the orb; drag the orb to move the complete HUD.
- Matte slate panel and fine outline follow the current Windows HUD's default look.

## Android capabilities in this preview

- Provider-backed natural-language command planning through OpenAI-compatible HTTPS chat-completions endpoints: Gemini, OpenAI, Grok and OpenRouter presets, with editable endpoint and model.
- API key encryption at rest using an AES key held by Android Keystore.
- Accessibility screen text inspection on request, not continuous screen recording.
- System navigation actions: Back, Home, Recents, Notifications and Quick Settings.
- Opening installed apps by their launcher label and jumping directly to common Android settings (Wi-Fi, Bluetooth, display, sound, battery, apps, notifications, location and Accessibility).
- Clicking accessible controls by visible label, entering text into the currently focused editable field, scrolling and swiping.
- Android speech recognizer dictation into the prompt; this is voice-to-text, not yet the PC's realtime speech-to-speech session.
- Persistent foreground notification while the floating HUD is running.

## Install / setup

1. Open the [latest NyxExtended release](https://github.com/zmlsaggg/NyxExtended/releases/latest) and download the `Nyx-Android-...apk` asset.
2. Install the APK. Android may ask you to allow installation from the browser or file manager that opened it.
3. Open Nyx and choose a provider. You may leave the API key blank and add it later. The first request that needs AI will explain that the key is missing and offer a direct button to provider settings. Saved keys are encrypted with Android Keystore.
4. **Optional:** enable **Nyx — управление Android** in Android Accessibility settings only when you want Nyx to inspect the screen and operate controls. Without this permission, normal AI chat still works; device-action requests will explain how to enable it.
5. Tap **Allow display over other apps** and grant the overlay permission. Grant microphone permission to use dictation.
6. Start the floating Nyx HUD. Tap the orb to start dictation and tap it again to finish; the microphone button behaves the same way. The orb and prompt pill remain visible together. Try:
   - `Открой YouTube`
   - `Открой настройки Wi-Fi`
   - `Открой быстрые настройки`
   - `Найди кнопку Поиск и введи коты`
   - `Прокрути вниз`
   - `Нажми Bluetooth`

The APK is a debug-signed preview. When installing over an earlier APK signed with a different temporary key, uninstall the old build first. Uninstalling erases the app's locally stored provider key and settings.

The AI provider is called directly from the phone over HTTPS. When Accessibility is enabled, the visible text tree is included with the request. When it is disabled, Nyx tells the model that phone control is unavailable and continues as a normal chat assistant.

## Android boundaries

Nyx does not have root access and does not silently grant itself privileged permissions. The overlay permission is required to display the floating widget; Accessibility is optional and is requested only for on-device reading/actions. Android remains in control of permission dialogs, protected screens and restricted settings. To protect the user, Nyx will not automatically activate controls whose labels indicate deleting data, sending/submitting, purchasing/paying, uninstalling, granting permissions or factory reset. Review those actions yourself.

The current preview does **not** stream screenshots/video, run Gemini Live/OpenAI Realtime speech-to-speech, automate games or bypass protected Android dialogs. It uses accessibility text and the Android speech recognizer for dictation. A future MediaProjection feature would require a separate Android system-consent prompt.

## Build locally

Requires JDK 17, Android SDK 35 and Gradle 8.10.2:

```bash
cd android
gradle --no-daemon :app:assembleDebug
```

APK output:

`android/app/build/outputs/apk/debug/app-debug.apk`

The Android workflow builds the APK on Android-module changes. Pushes to `main` publish or refresh the Android preview asset in GitHub Releases.
