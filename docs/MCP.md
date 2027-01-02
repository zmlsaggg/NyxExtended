# Nyx for coding agents (MCP)

`nyx/slip_mcp.py` exposes Nyx to any MCP client: Claude Code, Antigravity CLI (agy), Codex, Cursor.

## Two ways to use it

| Mode | Tools | Who decides each step |
|---|---|---|
| **Delegate** | `slip_run_task(goal, window)` | Nyx's own Gemini Live agent. One call. |
| **Drive** | `slip_attach` → `slip_act` … → `slip_done` | The coding agent's own model (Haiku, Hydrogen, any fast model). No Gemini Live. |

Also: `slip_windows` (what can be attached), `slip_observe` (fresh look), `slip_instant` (millisecond shortcuts, no model).

When a coding agent drives, every `slip_act` goes through the same pipeline as a Live run:
- the window lock: input only reaches the attached window;
- control names are resolved through Windows accessibility;
- typing is checked against the field that has the cursor, and copy is confirmed on the clipboard;
- the Explorer sandbox and drop guard apply;
- repeat and loop guards apply;
- Nyx waits for the screen to settle.

Each result says what ran, what changed and why anything was refused, and includes a fresh frame.

Risky steps (send, delete, pay, submit) follow the operator's setting `SLIP_MCP_CONFIRM`, never the calling model's choice:
- `block` (the default) refuses them. There is no pending prompt; the operator must do the step manually.
- `ask` prompts the Windows operator for **one direct action**. Send a consequential step alone. Batches containing a flagged step are refused, not pre-approved. Delegated `slip_run_task` runs still block.
- `auto` lets them through, and is for test pages only.

For `ask`, set `"env": {"SLIP_MCP_CONFIRM": "ask"}` on the Nyx server entry in your MCP client and restart the server. Keep the target window in front and review its contents before choosing Yes. No is the default. A timeout (30 seconds), takeover, changed target or missing dialog refuses the action. A message in chat cannot approve it.

`commit_barrier` describes the **effect**, not the key or button. For example, running a reviewed notebook cell that only prints device information on an existing runtime is not a submission. A cell that publishes data, deletes files or provisions paid resources needs the barrier. If you cannot verify what will run, stop and ask. Never remove the flag to retry a refused action.

## Setup

```
claude mcp add --scope user nyx -- <repo>\.venv\Scripts\python.exe <repo>\nyx\slip_mcp.py
agy mcp add nyx <repo>\.venv\Scripts\python.exe <repo>\nyx\slip_mcp.py
```

Allow only these tools, not everything:
- **Claude Code:** `--allowedTools "mcp__nyx__*"`.
- **agy:** `--settings '{"permissions":{"allow":["mcp(nyx/slip_act)", ...]}}'`.

## Measured (2026-12-16)

Setup:
- **Task:** the mock contact form, structured: 6 fields, a dropdown, a checkbox and Submit.
- **Check:** the page's own result title, regardless of what the agent claims.
- **Runs:** 2 per cell, on the main monitor.

| Client, model | Drive (own model) | Delegate (Nyx Live) |
|---|---|---|
| Claude Code, Haiku, effort medium | 2/2, 22.2 s / 22.6 s, $0.008 a run | 2/2, 32.4 s / 38.5 s, $0.0035 + Gemini Live |
| agy, gemini-4-hydrogen-medium | 2/2, 48.0 s / 33.3 s | 2/2, 25.2 s / 32.2 s |

Rerun: `python tests/mcp/agents_mcp.py claude|agy direct|delegate [repeats]`. Protocol check without a model: `python tests/mcp/smoke_mcp.py`.

## Haiku as a brain in Nyx's own bar

You can type a request in the bar and have Haiku do it: Claude Code (Haiku, effort medium) drives the bar's target window through these same tools, with no Gemini Live involved.
- **One request:** start it with `haiku:`, e.g. `haiku: fill in this form`. Starting with `live:` forces Gemini Live for one request.
- **Always:** open `/settings` and set Brain to Haiku. The setting only applies to requests typed in the bar, never to benchmark runs.
- **What Haiku can use:** attach, act, observe, done and instant. It has no shell, no files and no hand-off back to Live, and input is locked to the target window.
- **Voice** always uses Gemini Live.
- **Measured** on the form page through the bar's own path (`tests/mcp/bar_haiku.py`): passed in 22 s, with every step shown in the bar as it happened.

## Choose the brain: Live, any coding agent, or a combination

Open `/settings` in the bar. The **Brain** row offers:
- **Gemini Live:** the default. It acts and talks, and always works on its own.
- **Gemini Live 1 (preview):** the 12-16 model. Tool calls are about 25% faster, but quota is small (5 requests a minute, used up after ~18 tasks).
- **Haiku / Hydrogen / any other driver:** a coding-agent CLI drives the window itself through the tools above. No Live is involved.
- **Live + Haiku planner / Live + Hydrogen planner:** Live acts and talks; the planner writes a plan, checks every "done" against the screen, and gives advice when Live is stuck.

A prefix picks for one request: `haiku: ...`, `hydrogen: ...`, `live: ...` (the driver's `prefix` in nyx/brains.json).

**Add your own** in `nyx/brains.json`:
- **A driver:** any CLI that can use MCP tools, given its argument list. Placeholders: `{prompt}`, `{mcp_config}`, `{claude_tools}`, `{agy_settings}`.
- **A planner:** `{"claude_model": "..."}`, or `{"cmd": [..., "{prompt}"]}` for any CLI that prints a reply.

The bar's status works with any client, because it reads Nyx's own tool log (`results/mcp_events.jsonl`).

## Connect Nyx to your agent

```
python nyx/slip_connect.py claude | agy | codex | cursor | desktop
python nyx/slip_connect.py json            # entry for any other MCP client
python nyx/slip_connect.py remove <client>
```

Clients registered this way default to `SLIP_MCP_CONFIRM=block`. Only the person running the server can change that, through the server's environment.

## Nyx as an MCP client: lazy plugins

Nyx can also *use* external MCP servers. The catalog is `nyx/mcp_registry.json` (Blender, Meshy, Rodin, ComfyUI, FFmpeg, Desktop Commander, Playwright, YouTube Transcript, Memory, Context7, GitHub). Nothing is installed or started at startup:

- each plugin's status (`not_installed` → `installed_disabled` → `active`) lives in `%LOCALAPPDATA%/Nyx/mcp_config.json` (`NYX_MCP_CONFIG` overrides);
- only `active` servers are launched, and only their tools (`mcp_<plugin>_<tool>`) are declared to the model — inactive plugins cost no context;
- install/enable/disable by voice or text: the model calls `manage_mcp_plugin(plugin_id, action)` ("connect Blender", "download the FFmpeg plugin"); downloads run in the background, and tools enabled mid-session are callable right away via `action="call"`;
- powerful plugins (Desktop Commander, Playwright) require the operator's approval through Nyx's normal Safety barrier before install, enable or any tool call — the model cannot self-approve;
- in the bar, open `/settings` and scroll to the MCP rows: click downloads, click again enables, click again disables.

Manage them from a terminal too:

```
python nyx/mcp_lazy.py list
python nyx/mcp_lazy.py --status-json
python nyx/mcp_lazy.py enable ffmpeg            # --yes = operator confirmed (dangerous plugins)
```

## Music & MIDI plugins

Two music entries in the catalog (`mcp_registry.json`, category "Music & MIDI"):

- **`nyx-midi` — Nyx MIDI Lab (bundled, no downloads).** A local MCP server shipped in `nyx/midi_mcp.py` (stdlib only): `midi_generate` composes chord pad, melody, bass and drums from a prompt/style/key/mood/progression and writes a `.mid` under `results/music/`; `midi_chords` writes pad+bass progressions; `midi_inspect` reads any `.mid` back; `audio_to_midi` transcribes mp3/wav (a sung/hummed melody works) with Spotify's Basic Pitch when installed (`uvx --from basic-pitch basic-pitch` once). Generation is deterministic per prompt+seed, so "the same dreamy lofi loop, 16 bars" reproduces.
- **`fl-studio` — FL Studio over MCP.** Deep control of FL Studio 2025/2026 (notes/slides into the Piano Roll, playlist and mixer patterns) via rosasynthesiz/flstudio-mcp. Needs FL Studio running with a virtual MIDI port (loopMIDI on Windows) and its Piano Roll helper script; FL's API cannot load new VSTs, so hang the instrument channel yourself first. It also works straight from Gemini CLI: `gemini mcp add fl-studio -- uvx --from git+https://github.com/rosasynthesiz/flstudio-mcp flstudio-mcp`. Marked dangerous: enable/call goes through the Safety barrier.

Ask by voice or text — "сделай грустный лоу-фай бит в ля миноре, 16 тактов" or "подключи фрути и пропиши партию" — or toggle them in `/settings` like any other plugin. The `.mid` files from `nyx-midi` drop straight into FL Studio's Piano Roll.

## Live reconnects

Gemini Live sessions store the latest `session_resumption_update` handle and pass it on reconnect, so a dropped connection (1011 high demand, `go_away`, WebSocket close) resumes the conversation instead of restarting the model. The reconnect intro restates the goal, completed steps and checklist and names the interrupted step, which is redone from the current screen — completed actions are not repeated. Background frames never interrupt a running step, and a SAFETY finish is treated as a refusal (goal kept, re-asked from the current screen), not as a disconnect.
