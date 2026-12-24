<p align="center">
  <img src="docs/logo.png" width="150" alt="Nyx — animated glass orb assistant">
</p>

<h1 align="center">NyxExtended</h1>

<p align="center">
  <b>A cross-device AI assistant that can see your screen, talk with you and operate your apps.</b><br>
  Extended Windows desktop client and native Android companion, built on the original Nyx project.
</p>

<p align="center">
  <a href="https://github.com/zmlsaggg/NyxExtended/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/zmlsaggg/NyxExtended?style=flat-square"></a>
  <img alt="Windows" src="https://img.shields.io/badge/Windows-10%20%2F%2011-8b93a7?style=flat-square">
  <img alt="Android" src="https://img.shields.io/badge/Android-companion-8b93a7?style=flat-square">
  <img alt="Voice providers" src="https://img.shields.io/badge/Voice-Gemini%20%7C%20OpenAI%20%7C%20Grok-8b93a7?style=flat-square">
</p>

<p align="center">
  <a href="#about">About</a> ·
  <a href="#what-weve-added">What’s new</a> ·
  <a href="#inherited-from-the-original-nyx">Original capabilities</a> ·
  <a href="#download-and-setup">Download</a> ·
  <a href="#credits">Credits</a>
</p>

<table>
  <tr>
    <td><img src="docs/demo_form.webp" alt="Nyx filling a form using Windows UI automation"></td>
    <td><img src="docs/demo_2048.webp" alt="Nyx playing a game and checking the result"></td>
  </tr>
  <tr>
    <td align="center"><sub>Interacting with a form through the desktop agent.</sub></td>
    <td align="center"><sub>Visual interaction with an app and result verification.</sub></td>
  </tr>
</table>

## About

**NyxExtended is an actively developed extension of [Kryzern/Nyx](https://github.com/Kryzern/Nyx), not a re-upload of the original project.**

The goal is to take the original screen-aware Windows assistant further: expand provider choice, improve the desktop HUD, make the assistant feel more like a persistent companion, and bring the experience to Android.

The repository contains:
- a native Windows desktop assistant and its floating HUD;
- a provider layer for realtime voice and text/API models;
- a native Android companion with a floating overlay and Accessibility integration;
- the agent runtime, safety controls, MCP interface, tests and installer/build workflows.

This is a work in progress. Features and provider compatibility can vary by platform and release.

## What we’ve added

### More AI providers

Choose a realtime voice provider or a separate model for typed tasks instead of being locked to one service.

**Realtime voice**
- Google Gemini Live
- OpenAI Realtime
- xAI Grok Voice

**Typed/API task providers**
- Gemini API
- OpenAI
- Grok API
- DeepSeek
- OpenRouter

Provider credentials can be entered during setup where supported or later in settings. OpenAI and xAI realtime services require their own API access and may incur provider charges. Never commit API keys to the repository.

### Customizable desktop companion

- Multiple animated assistant identities and orb skins.
- Movable and resizable floating HUD.
- Configurable panel appearance and visual feedback.
- Microphone, speaker, provider and assistant settings in one place.
- Persistent user preferences between launches.

### Android companion

A separate native Android app brings Nyx to mobile. It has a floating assistant overlay, provider configuration and an optional Android Accessibility bridge for interacting with supported controls, launching apps, typing and system navigation.

The Android client is a native companion — it does not run the Windows executable inside Android.

See [Android setup](ANDROID.md) and the [Android source](android/).

### Agent and workflow improvements

- Context and action-flow improvements in the desktop agent.
- Safer interaction with UI controls and visual-only applications.
- Local run history for inspecting what the assistant saw and did.
- MCP integration so compatible external agents can use Nyx as a computer-use tool.
- Windows installer and automated build workflows.

Some newer HUD and repeat-mode work may be available on the development branch before it reaches a stable release. Check the [pull requests](https://github.com/zmlsaggg/NyxExtended/pulls) and [releases](https://github.com/zmlsaggg/NyxExtended/releases) for the exact state.

## PR #14: adaptive actions and configurable HUD

The development branch also adds the following improvements:

- **Adaptive action guard:** prevents replaying an identical click batch after it has already changed the screen. Nyx must inspect a fresh frame and plan the next action from the updated state.
- **Sequential repeat:** optional and disabled by default. Each repeat starts as a separate task process only after the previous run reports a successful `done`. Errors, cancellation and unverified outcomes stop the sequence.
- **Manual mouse mode:** optionally allows physical mouse movement and clicks while Nyx is active; keyboard takeover and the emergency stop remain available.
- **Wake-name gate:** optional voice gate for “Nyx” / “Nix”, “Cortana” and “Alice”. It uses the selected Live provider's transcription; it is not offline wake-word detection.
- **HUD appearance:** Matte, Glass and Crystal panel modes, an expanding orb press ripple, refined skin controls and a prompt that follows the selected assistant identity.
- **Multi-window HUD:** option to open two additional stacked Nyx widgets for separate tasks.

The same PR adds regression coverage for adaptive click handling, repeat-process arguments and wake-name aliases, plus the [Forge integration scope](docs/FORGE_SCOPE.md). Forge's research/training assets are not bundled or represented as a runtime port.

## Inherited from the original Nyx

The following capabilities come from the upstream project and remain part of NyxExtended:

- **Screen + voice in one session.** The assistant can receive microphone input and a live view of the active screen, understand references such as “this button” or “the other tab”, and speak while it works.
- **Windows UI Automation.** It can identify and operate accessible buttons, fields, menus, tabs, checkboxes and other controls by their labels.
- **Visual interaction.** For apps that expose few or no accessibility labels, it can use screen analysis, OCR, keyboard and pointer actions.
- **Virtual cursor.** Desktop actions can use a cursor controlled by Nyx rather than taking over the user's physical mouse.
- **Result verification.** The agent can inspect the screen after actions and check whether the requested result was actually reached.
- **Diagram creation.** It can generate structured diagrams and charts for supported tools such as Excalidraw and draw.io.
- **Instant commands.** Common navigation and editing commands can be handled locally without a full model round-trip.
- **Safety controls.** Risky actions can be restricted or require confirmation; the user can interrupt or take control.
- **MCP server.** Compatible clients can call Nyx's computer-use tools through the Model Context Protocol.

These are inherited project capabilities, not claims that every feature works identically on every app, provider or device.

## Download and setup

### Windows

1. Open [Releases](https://github.com/zmlsaggg/NyxExtended/releases).
2. Download the latest **Nyx x64 setup** installer asset.
3. Run the installer. The desktop client targets Windows 10/11 x64.
4. Open settings to choose providers and add the API credentials you want to use.

The latest release page is the source of truth for available installers. Do not use an old workflow artifact as though it were a published release.

### Android

Open the [Android preview release](https://github.com/zmlsaggg/NyxExtended/releases/tag/android-v0.1.0-preview) and download the APK from its Assets section. Follow [ANDROID.md](ANDROID.md) for setup and permissions.

Android Accessibility access is optional and should only be enabled if you want Nyx to interact with supported Android controls.

## Building from source

The project contains Python agent code, a native Rust/Direct3D Windows HUD, and a separate Android application.

```powershell
git clone https://github.com/zmlsaggg/NyxExtended.git
cd NyxExtended

py -3.12 -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt

cargo build --release --manifest-path bar\Cargo.toml
```

For installer creation and the test suite, see the scripts and workflows in the repository. Android build instructions and implementation details are in [android/README.md](android/README.md).

## Repository layout

| Path | Purpose |
|---|---|
| `nyx/` | Agent runtime, providers, computer-use actions, safety and MCP |
| `bar/` | Native Windows HUD (Rust / Direct3D) |
| `android/` | Native Android companion |
| `installer/` | Windows installer build |
| `tests/` | Automated tests |
| `bench/` | Evaluation and task benchmarks |
| `docs/` | Screenshots, provider notes and project documentation |
| `scripts/` | Development and build utilities |

## Safety and privacy

NyxExtended can send screen content and microphone audio to the AI provider selected by the user. Review that provider’s privacy policy and API terms before use.

- Use API keys only in the app’s credential/settings flow or a local environment variable.
- Do not share recordings or local run logs unless you have checked their contents.
- Keep confirmation enabled for actions such as sending, deleting or purchasing.
- Interrupt the assistant if it starts acting outside the requested task.

Computer-use automation is inherently imperfect. Supervise important actions and keep backups of important data.

## Credits

**NyxExtended is maintained by [@zmlsaggg](https://github.com/zmlsaggg).**

This project is based on **[Nyx by Kryzern](https://github.com/Kryzern/Nyx)**. The original project’s visual identity, core architecture and inherited capabilities are acknowledged here; upstream authorship and applicable license terms remain theirs. Please visit the original repository for its history and the original author’s work.

- Original author / upstream: [Kryzern](https://github.com/Kryzern)
- Extended project / maintenance: [zmlsaggg](https://github.com/zmlsaggg)
- Upstream repository: [Kryzern/Nyx](https://github.com/Kryzern/Nyx)
- This fork: [zmlsaggg/NyxExtended](https://github.com/zmlsaggg/NyxExtended)

Community inspiration: the interactive choice prompt and reconnect handoff were adapted from
[@cristif4in's Nyx fork](https://github.com/cristif4in/Nyx); the opt-in project-notes pattern was
inspired by [@verziqp-ops's Nyx enhancements](https://github.com/verziqp-ops/Nyx/pull/1).
Thanks to both for sharing their experiments.

## Live-agent research and added features

The recent [OpenAI Skydive](https://openai.com/index/meet-skydive/) and its [feature guide](https://learn.chatgpt.com/docs/features/skydive) informed this round of UX work. Nyx already streams the desktop and voice while a session runs; this update adds typed steering during ordinary tasks, adjustable cursor speed, user-editable custom instructions, and a confirmed per-project memory reset.

A few open-source projects reviewed for ideas:

- [UI-TARS Desktop](https://github.com/bytedance/UI-TARS-desktop) — visual GUI operation, local and remote operators, visual feedback. The repository is archived by its owner; it is referenced, not adopted as a dependency.
- [OpenLive](https://github.com/katipally/openlive) — on-device VAD, speech recognition/synthesis and barge-in for voice agents.
- [Gander](https://github.com/Omni-Interaction-Gander/Omni-Interaction-Agent) — full-duplex voice, continuous audio-visual perception and asynchronous long-running tasks.
- [Open Interpreter 01](https://github.com/openinterpreter/01) — voice-first desktop/mobile interface with app, browser and file operations. Its AGPL-3.0 code is reference-only.
- [Alice DesktopAI](https://github.com/wingblow/Alice-DesktopAI) — voice assistant UX, MCP tools and persistent memory.

These repositories were reviewed for architecture and feature inspiration; no source code from them was copied into NyxExtended.

**Custom instructions:** create or edit the file at %LOCALAPPDATA%/Nyx/custom_instructions.md. Nyx reads up to 4,000 characters as personal preferences. They do not override safety rules, tool permissions or confirmation prompts.

**Cursor speed:** Settings → Mouse speed → Slow / Normal / Fast. The setting controls the on-screen cursor animation speed.

**Project memory:** ask Nyx to clear a named project's saved notes; the reset requires confirmation.

## License

The upstream repository currently does not declare a license. Until licensing is clarified upstream, do not assume that this fork grants additional rights to redistribute or relicense upstream code. See the [original repository](https://github.com/Kryzern/Nyx) for the source project's current licensing status.
