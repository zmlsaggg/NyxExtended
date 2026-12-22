<p align="center">
  <img src="docs/logo.png" width="150" alt="Nyx: a glass orb with particles orbiting inside">
</p>

<h1 align="center">Nyx</h1>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="README.ru.md">Русский</a> ·
  <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <b>Talk to your PC. It watches the screen and does it.</b><br>
  An open-source Skydive, built for Windows, because everyone else only builds for the Mac.<br>
  Press <kbd>Ctrl</kbd> + <kbd>Space</kbd>, say "add up this invoice in Calculator" or "fill this in from my résumé", and watch it happen :)
</p>

<p align="center">
  <a href="https://github.com/zmlsaggg/NyxExtended/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/zmlsaggg/NyxExtended?style=flat-square"></a>
  <img alt="Windows 10 and 11" src="https://img.shields.io/badge/windows-10%20%7C%2011-8b93a7?style=flat-square">
  <img alt="Realtime voice providers" src="https://img.shields.io/badge/voice-Gemini%20%7C%20OpenAI%20%7C%20Grok-8b93a7?style=flat-square">
  <img alt="MCP server" src="https://img.shields.io/badge/MCP-server-8b93a7?style=flat-square">
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="#using-it">Using it</a> ·
  <a href="#safety">Safety</a> ·
  <a href="#benchmarks">Benchmarks</a> ·
  <a href="#use-it-from-other-agents-mcp">MCP</a> ·
  <a href="#building-from-source">Building</a>
</p>

> [!WARNING]
> **Work in progress / experimental preview.** Nyx drives your real Windows apps and is under active development, things can still miss or break on unfamiliar UIs. Keep <kbd>F12</kbd> (or moving your mouse) handy to stop a run anytime. By using this app you acknowledge the risks of AI controlled computer-use. I am not liable for any damage caused to your system.

<table>
  <tr>
    <td><img src="docs/demo_form.webp" alt="Nyx filling a contact form in 1x real time using its virtual cursor"></td>
    <td><img src="docs/demo_2048.webp" alt="Nyx playing 2048 in 1x real time until hitting 300+ points"></td>
  </tr>
  <tr>
    <td align="center"><sub>Filling a contact form with its virtual cursor (1× real time).</sub></td>
    <td align="center"><sub>Playing 2048 to 300+ points and checking the screen before done (1× real time).</sub></td>
  </tr>
</table>

## Why I built it

Skydive was the final spark to release this, but since April I've wanted a Jarvis for Windows: something I can just talk to while I keep working, that looks at what's on my screen and does the boring part. The agents that do this well are mostly Mac-first, or locked to one company's subscription, and most of them drive your real mouse, so you have to sit there and watch.

Nyx, on the other hand is a Skydive-style agent that's open source and Windows-first, instead of yet another Mac app (why are there SO many?!).

Nyx streams your screen and voice to the selected realtime provider — Gemini Live, OpenAI Realtime or Grok Voice — which hears you, sees what's happening and acts through Windows itself: buttons, fields and menus are pressed by name through UI Automation, and clicks go through a virtual cursor of its own, so your mouse stays yours. It talks back while it works, and it checks the screen before it says it's done.

## Fork additions

This fork is maintained by [@zmlsaggg](https://github.com/zmlsaggg). It keeps the upstream project's original authorship, attribution and license intact while extending the Windows client with additional realtime/API providers, animated assistant identities, a configurable desktop widget, sequential repeat runs, adaptive action guards, context optimizations and a native Android overlay assistant.

The upstream [Forge](https://github.com/Kryzern/Nyx/tree/main/forge) tree is a separate research/training toolchain, not a drop-in runtime component. It depends on local model checkpoints, Holo datasets and GPU-oriented training tools. NyxExtended does not silently bundle those datasets or weights; the runtime-safe adaptive action guard is implemented in the desktop agent instead. See [Forge porting scope](docs/FORGE_SCOPE.md).

## Desktop widget options

Open the gear next to the speaker and microphone to configure the HUD:

- **Panel background:** Matte (the original slate style), Glass (transparent liquid glass), or Crystal (the clearest material).
- **Repeat after success:** off by default. When enabled, Nyx starts a fresh run only after the previous run has returned a successful "done" result; the next run never overlaps the active one.
- **Multi-task windows:** opens two additional Nyx HUDs stacked below the main widget. Each window can run its own task; disable the option to close the extra windows.
- **Allow manual mouse:** lets your physical mouse move and click while Nyx is working. Nyx still observes the screen again before the next action; keyboard takeover and emergency stop remain available.
- **Wake name mode:** requires “Nyx”, “Cortana” or “Alice” before a voice request is accepted. This currently uses the selected Live provider's speech transcription as the wake-name gate; it is **not** an offline, on-device wake-word detector, so audio is still streamed to that provider while the Live session is active.
- **Orb press feedback:** tapping the orb triggers an expanding animated ripple. Skin arrows are intentionally tiny; the input hint follows the selected skin (for example, “Ask Cortana”).

The repeat option is intended for deliberately repeated tasks, not for preventing normal agent planning. Nyx must inspect the latest frame after a successful click instead of replaying the same click batch.

## What it does

- **Hears and sees at the same time.** One live session gets your voice and a video of your screen, so "this", "that tab" and "the one on the left" just work. You can talk over it, add to a request while it's running, or type a message into the bar and send it as synthesized speech without ending the live session.
- **Leaves your mouse alone.** Clicks go through a black virtual cursor that Nyx draws itself. You can keep typing in another window while it works in its own.
- **Uses apps the way they're built.** Buttons, fields, dropdowns, checkboxes and tabs are read and pressed by name through Windows accessibility, not guessed from pixels. Dropdown picks are confirmed, typing is checked against the field that really has the cursor, and copies are checked on the clipboard.
- **Handles apps with no labels too.** Blender, games and canvases expose nothing to Windows, so for those Nyx reads the screen with Windows' own OCR (about 70 ms), presses keys where the app expects them, and checks the result by sight.
- **Draws diagrams and charts properly.** Ask for a flowchart or a bar chart and it lays it out in code and pastes it as real, editable shapes in Excalidraw or draw.io, or as a picture anywhere else. No wobbly hand-drawn lines.
- **Checks before it says done.** Games, targets ("get to 128") and apps it can't read get a final look at the screen before the answer is shown. Answers that contradict themselves (naming the pricier shop as cheaper), or leave out the gap you asked for ("and by how much?"), are sent back once.
- **Instant commands.** "New tab", "go back", "reload", "zoom in", "scroll to the top", "undo", "copy" run in milliseconds with no model call at all.
- **Swappable voice and API brains.** Choose Gemini Live, OpenAI Realtime or Grok Voice for speech-to-speech. For typed tasks, choose Gemini API, OpenAI, Grok API, DeepSeek or OpenRouter in `/settings`; these use classic screenshots and tool calls, not a Live audio/video session. Add provider keys in settings when ready.
- **An MCP server.** Claude Code, Codex, Cursor or agy can use Nyx as their hands on Windows, with the same safety rules.
- **Every run is recorded locally**, frame by frame, with a viewer, so when something goes wrong you can see exactly what it saw.

## Build artifacts and releases

Every push and pull request builds the self-contained Windows x64 installer on a Windows runner. Successful builds are attached to the workflow run as an artifact named `Nyx-<version>-x64-setup` (kept for 14 days).

To publish a version, push a semantic version tag such as `v0.2.0`:

```powershell
git tag v0.2.0
git push origin v0.2.0
```

The tag workflow builds the installer, embeds the same version in `nyx.exe`, and creates a GitHub Release with the installer attached. Release tags must use `vMAJOR.MINOR.PATCH`, for example `v0.2.0`.

The native desktop app targets Windows 10/11 x64. A separate experimental Android client is available from the Android Actions artifact; it uses Android Accessibility APIs and does not bundle the Win32/Direct3D executable.

## Install

1. Download the latest **`Nyx-<version>-x64-setup.exe`** installer from this repository's [Releases](https://github.com/zmlsaggg/NyxExtended/releases/latest) and run it. It installs just for you, no admin prompt, and brings its own Python, so there's nothing else to set up.
2. Optionally enter API keys for [Gemini](https://aistudio.google.com/apikey), [OpenAI](https://platform.openai.com/api-keys) and/or [xAI](https://console.x.ai). Leave any fields blank to add keys later in `/settings`. Keys are stored in Windows Credential Manager, never in a settings file.
3. Press <kbd>Ctrl</kbd> + <kbd>Space</kbd>, open `/settings`, and select **Voice AI**. Live voice stays available until you stop it (with a 24-hour safety timeout); typed one-shot tasks keep their normal shorter timeout.

Gemini Live remains the default. OpenAI Realtime and Grok Voice require their own API keys and are billed by their respective providers.

You'll need Windows 10 or 11. Uninstall from **Settings > Apps**, which also removes your local run logs.

<details>
<summary>Running from source</summary>

You'll need Python 3.12 and Rust.

```powershell
git clone https://github.com/zmlsaggg/NyxExtended.git
cd NyxExtended
py -3.12 -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
cargo build --release --manifest-path bar\Cargo.toml
cmdkey /generic:Nyx/Gemini /user:gemini /pass:your-key    # or: setx GEMINI_API_KEY "your-key"
scripts\Nyx.cmd
```

</details>

**Your first result:** open Calculator, press <kbd>Ctrl</kbd> + <kbd>Space</kbd> and type *work out 15% of 80*. Calculator should show **12** a few seconds later, and the bar says what it did.

## Android APK preview

The native Android client runs as a movable floating Nyx widget and can operate accessible Android controls, launch apps, type into focused fields and use system navigation. Download the latest successful [Android preview APK workflow artifact](https://github.com/zmlsaggg/NyxExtended/actions/workflows/android-debug.yml). Setup, provider configuration and permission details are in [ANDROID.md](ANDROID.md).

## Voice providers

See [Realtime voice providers](docs/VOICE_PROVIDERS.md) for provider selection, API-key setup and transport details.

## Using it

Press <kbd>Ctrl</kbd> + <kbd>Space</kbd>, then type a request and press <kbd>Enter</kbd>, or press <kbd>Ctrl</kbd> + <kbd>Shift</kbd> + <kbd>Space</kbd> and just talk. Nyx works in the window you were using when you asked.

| Key | Action |
|---|---|
| <kbd>Ctrl</kbd> + <kbd>Space</kbd> | Show or hide the bar |
| <kbd>Ctrl</kbd> + <kbd>Shift</kbd> + <kbd>Space</kbd>, or the mic button | Live voice: talk, interrupt, add to what it's doing |
| Click the prompt while Live is active | Type a message and press <kbd>Enter</kbd>; Nyx speaks it into the same Live session |
| Type <kbd>/settings</kbd> in the prompt | Change microphone, voice AI provider, API keys, brain, permissions and orb skin |
| Unlock the orb | Drag Nyx to reposition it; drag the resize handle to change orb size |
| Repeat control (↻) | Keep the prompt visible and re-run the same typed API-brain task after each completed cycle; Stop ends the loop |
| <kbd>F12</kbd>, <kbd>Esc</kbd> twice, or the stop button | Stop |
| Move your mouse or type in that window | You take over, and Nyx stops |

While Live is active, click the prompt, type a message and press <kbd>Enter</kbd>. Nyx uses the Windows speech synthesizer to turn it into audio and feeds that audio through the same Live microphone stream. No virtual microphone, audio cable or extra driver is required; speaking into the physical mic can still interrupt typed speech.

Use <kbd>/settings</kbd> to choose an animated orb skin: **Nyx**, **Alice**, **Cortana**, **Siri**, **Alexa**, **Google Assistant** or **Bixby**. Each identity has its own locally rendered GPU animation; your selection is saved between launches. Unlock the orb to move the widget, and use the repeat control for continuous API-brain task cycles (Stop ends the loop).

If something else already uses Ctrl + Space (some keyboard layouts do), set `SLIP_HOTKEY_F8=1` to use <kbd>F8</kbd> and <kbd>Shift</kbd> + <kbd>F8</kbd> instead.

Some things to try:

| Say or type | What happens |
|---|---|
| *fill in this form, I'm Ada Lovelace, ada@example.com, UK, don't submit* | Fields, the country dropdown and the checkbox, and leaves Submit to you |
| *fill this in from my résumé in the other tab, don't submit it* | Reads one tab, fills the other, and refuses to submit |
| *which shop is cheaper for this GPU, and by how much?* | Compares two tabs, deals included, and answers in one line |
| *reply to Priya's email saying Thursday at 3 works* | Opens it, writes the reply and sends it |
| *sort these screenshots into folders by month* | Works in File Explorer |
| *play this 2048 game until you get the 128 tile* | Plays, notices the tile and stops |
| *make a diagram of how a request flows through our API* | Lays it out and pastes it as editable shapes |
| *delete the cube and add a monkey head* | Blender, with no readable labels at all |
| *new tab*, *go back*, *zoom in*, *undo* | Instant, no model |
| `/settings` | Microphone, speaker, voice provider, API keys, Brain, permissions and orb skin |
| `gemini-api: …`, `openai: …`, `grok-api: …`, `deepseek: …`, `openrouter: …` | Use a classic screenshot/API brain for one request |
| `haiku: …`, `hydrogen: …`, `live: …` | Use that brain for one request |

## Safety

Nyx works on your real apps, so it's careful about anything you can't undo.

- **Your words win.** Say "don't submit" or "don't send" and that button, and Enter in a form field, are refused for that request.
- **Sends, deletes and payments.** You choose when you install, and in `/settings` > Permissions: **Ask** (the default) shows "going ahead in 3 s" so you can stop it, **Never** refuses and tells you what's left for you, **Go ahead** doesn't wait. The MCP server refuses them unless you change `SLIP_MCP_CONFIRM`.
- **It never gets around robot checks.** A captcha or "unusual traffic" page stops the run and says so.
- **It stays in its window.** Input only reaches the window it's working in. Closing that window, or the last tab of a browser, is refused.
- **Files stay where they belong.** File Explorer runs can be fenced into one folder (`--sandbox`), and drops onto other folders are refused.
- **You can always take over.** Moving the mouse or typing in its window stops it, and so do <kbd>F12</kbd>, <kbd>Esc</kbd> twice and the stop button.

Every one of these has its own switch, so nothing is hidden behind a single "safe mode".

## Benchmarks

`bench/v2_suite.py` runs real tasks and checks each result itself (the page's own state, Calculator's display, the files in the folder), never the agent's claim. These are single runs on my machine on 19 December 2026, with Gemini Live.

**I tested it in the worst case: a 3440×1440 ultrawide.** That's the most screen to read and the smallest text per frame, so on a normal 1080p or 1440p monitor your runs should be even better.

| Task | Result | Time | Actions |
|---|:---:|---:|---:|
| Fill in a contact form, dropdown and checkbox included | ✅ 4/4 | 9.7 s | 2 |
| Add the cheapest cable and a wireless mouse to a cart | ✅ | 4.7 s | 2 |
| Read an email and reply to it | ✅ | 11.5 s | 3 |
| Add up an invoice in Calculator | ✅ | 7.5 s | 2 |
| Calculator: 12 + 30, 9 × 8, √144, 15% of 80 | ✅ 4/4 | 5.8–7.7 s | 1–2 |
| File Explorer: new folder, rename, move, copy, two-step | ✅ 5/5 | 5.3–19.1 s | 1–2 |
| Tidy a messy folder into Bills, Invoices, Music, Pictures… | ✅ | 19.7 s | 7 |
| Sort screenshots into folders by month | ✅ | 9.7 s | 5 |
| Compare a GPU's price across two shop tabs, deals counted | ✅ 3/3 | 6.0 s | 1 |
| Fill a job application from a résumé tab, without submitting | ✅ 3/3 | 19.6 s | 6 |
| Close one tab, open three sites | ✅ 2/2 | 10.1–13.3 s | 1–2 |
| Look something up on Wikipedia, then compute with it | ✅ | 17.1 s | 3 |
| How many stars does llama.cpp have? | ✅ | 16.3 s | 4 |
| Flowchart in Excalidraw | ✅ | 7.6 s | 1 |
| 2048 until the 128 tile, then stop | ✅ | 29.8 s | 14 |
| Play given moves on a chess board | ❌ stalls | | |
| Two lookups that went through Google | ⛔ robot check | | |

To be fair about these:

- The forms, shop, mail and invoice are small local pages I wrote, so the result can be checked exactly. Wikipedia, GitHub, Excalidraw, 2048 and the chess site are the real sites.
- The first pass of 31 tasks was 25/31. I then fixed three bugs it found (a dropdown choice being lost, a half-answered question, and diagrams not pasting onto an empty board) and re-ran those tasks; the 4/4 and 3/3 rows are the re-runs.
- Gemini Live varies run to run, so single runs are noisy. Times are from the request to done, model included, and the model is most of it.
- Robot checks count as failures here, because Nyx stops at them on purpose.

Rerun any of it with `.\.venv\Scripts\python bench\v2_suite.py --only web-form,calc-add --repeats 3`. [docs/EVALUATION.md](docs/EVALUATION.md) has the longer history.

## Use it from other agents (MCP)

`nyx\slip_mcp.py` makes Nyx the hands of any MCP client. The client can delegate a whole task to Nyx, or drive step by step with its own model, through the same window lock, accessibility names and safety rules.

```powershell
# installed:
claude mcp add --scope user nyx -- "$env:LOCALAPPDATA\Programs\Nyx\python\python.exe" "$env:LOCALAPPDATA\Programs\Nyx\nyx\slip_mcp.py"
# from source:
claude mcp add --scope user nyx -- <repo>\.venv\Scripts\python.exe <repo>\nyx\slip_mcp.py
```

| Tool | What it does |
|---|---|
| `slip_run_task` | Hand Nyx a whole task: its own Gemini Live agent does it |
| `slip_windows`, `slip_attach` | List windows, then lock onto one |
| `slip_act` | Run 1–8 steps (click by name, type, keys, scroll, drag), get back what changed and a fresh frame |
| `slip_observe`, `slip_find` | Look again, or find text on the page |
| `slip_paste_diagram` | Lay out and paste a diagram or chart |
| `slip_instant` | Millisecond shortcuts, no model |
| `slip_done` | Finish, with a quick check of the screen |

Risky steps follow your setting (`SLIP_MCP_CONFIRM`), never the calling model's. It defaults to refusing them. More in [docs/MCP.md](docs/MCP.md).

## Brains

| Brain | Use it with | Notes |
|---|---|---|
| **Gemini Live** (`gemini-4-live`) | default | Hears, sees the screen as video, talks back. Always the voice. |
| **Claude Haiku** | `haiku:` or `/settings` | Through Claude Code, with only Nyx's tools and no shell |
| **Gemini API** | `/settings` or `gemini-api:` | Classic screenshot + tool loop; requires Gemini API key |
| **OpenAI** | `/settings` or `openai:` | Classic screenshot + tool loop; requires OpenAI API key |
| **Grok API** | `/settings` or `grok-api:` | Classic screenshot + tool loop; requires xAI API key |
| **DeepSeek** | `/settings` or `deepseek:` | Fireworks OpenAI-compatible API |
| **OpenRouter** | `/settings` or `openrouter:` | OpenAI-compatible API; requires OpenRouter key |
| **Gemini Hydrogen** | `hydrogen:` | Through agy |

Add your own in `nyx/brains.json`.

## How it works

- **Frames from the GPU.** The screen is captured with DXGI and only the target app's area is sent, at high detail by default, so small text stays readable on wide monitors.
- **Accessibility first.** Each step gets the app's on-screen controls in one batched UI Automation read, with menus and dialogs that are open on top listed first. The model clicks `Btn:Submit` by name, and only uses x,y for things that have no name.
- **Settle on pixels, not timers.** After each action Nyx waits until the screen stops changing (ignoring playing video), usually 0.2–0.7 s, instead of sleeping a fixed time.
- **Results that say what happened.** Every action comes back with what changed on screen, what was refused and why, and a fresh frame, so the model reacts to facts instead of guessing.
- **The bar** is a small native Rust app drawn with Direct3D, the same glass as [Heimdall](https://github.com/Kryzern/Heimdall).

## Privacy

While a request runs, Nyx sends your screen (the app it's working in) and, in voice mode, your microphone to Google's Gemini Live API. If you pick another brain, frames of that window go to that provider instead. Your key comes from your environment or Windows Credential Manager and is never written to disk by Nyx.

Every run is also saved on your PC in `results\runs`: the frames the model saw, its actions, and a 4 fps recording of the monitor it worked on, and `nyx\runview.py` turns them into a page you can step through. Nothing is uploaded. Set `SLIP_RUNLOG=0` to turn it off, and delete the folder whenever you like. There's no telemetry.

## Building from source

```powershell
cargo build --release --manifest-path bar\Cargo.toml                 # the bar
powershell -ExecutionPolicy Bypass -File installer\build.ps1         # the installer, into dist\ (needs uv and Inno Setup 6)
cd tests; ..\.venv\Scripts\python -m unittest test_voice test_v2_live_adapter test_v2_stream test_v2_executor test_v2_agent test_v2_runtime
```

| Folder | What's in it |
|---|---|
| `nyx/` | The agent: Live session, actions, accessibility, safety, voice, MCP server, brains |
| `bar/` | The bar (Rust, Direct3D) |
| `bench/` | The task suite and benchmarks |
| `tests/` | Unit tests, and MCP client tests in `tests/mcp` |
| `installer/` | Builds the Windows installer: its own Python, the bar and the agent in one setup |
| `android/` | Native Android APK, floating overlay, provider client and Accessibility bridge |
| `scripts/` | Launchers, Windows Sandbox test runs, a virtual monitor for tests, the logo renderer |
| `docs/` | MCP, evaluation history, development notes |

`tests/test_slip.py` moves the real mouse, so it's left out above: don't run it while you're using the PC.

## Status

Nyx is a preview. Things I know about:

- Windows only.
- Chess and other long games still drift.
- In apps with no readable labels (Blender, games), Nyx moves your real pointer into the window before pressing keys, because those apps send shortcuts to whatever is under it.

Issues and ideas are always welcome :)

## License

Not decided yet, while Nyx is a private preview.
