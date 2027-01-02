"""Nyx MIDI Lab: a bundled, dependency-free MCP server for music.

Tools: generate full MIDI songs/parts (chords, melody, bass, drums) from a
prompt/style/key/progression, inspect .mid files, and transcribe audio to
MIDI via Spotify's basic-pitch when it is installed. Standard MIDI files are
written and read with the stdlib only, so the plugin works offline and is
listed in mcp_registry.json as ``nyx-midi`` — no downloads required.

Run standalone: ``python nyx/midi_mcp.py`` (stdio JSON-RPC, MCP protocol).
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import random
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
READY_DIR = ROOT / "results" / "music"
PPQ = 480

NOTE_PC = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
SCALES = {
    "major": [0, 2, 4, 5, 7, 9, 11],
    "minor": [0, 2, 3, 5, 7, 8, 10],
    "dorian": [0, 2, 3, 5, 7, 9, 10],
    "mixolydian": [0, 2, 4, 5, 7, 9, 10],
    "pentatonic_minor": [0, 3, 5, 7, 10],
    "pentatonic_major": [0, 2, 4, 7, 9],
}
CHORD_QUALITIES = {
    "maj7": (0, 4, 7, 11), "m7": (0, 3, 7, 10), "add9": (0, 4, 7, 14),
    "dim": (0, 3, 6), "aug": (0, 4, 8), "sus4": (0, 5, 7),
    "m": (0, 3, 7), "7": (0, 4, 7, 10), "": (0, 4, 7),
}
# (semitone offset from tonic, quality) per mood
PROGRESSIONS = {
    "chill": [(0, "maj7"), (9, "m7"), (5, "maj7"), (7, "7")],
    "happy": [(0, "maj7"), (7, "maj7"), (9, "m7"), (5, "maj7")],
    "energetic": [(0, ""), (5, ""), (7, ""), (9, "m")],
    "dark": [(0, "m7"), (8, ""), (3, ""), (10, "7")],
    "lofi": [(0, "m7"), (8, "maj7"), (3, "maj7"), (10, "m7")],
    "epic": [(0, "m"), (8, ""), (3, ""), (10, "")],
}
MOOD_BY_STYLE = {
    "house": "energetic", "techno": "dark", "hiphop": "lofi", "lo-fi": "lofi",
    "lofi": "lofi", "rock": "epic", "metal": "dark", "pop": "happy",
    "ambient": "chill", "jazz": "lofi", "edm": "energetic",
}
MINOR_MOODS = {"dark", "lofi", "epic"}
DRUM_PATTERNS = {  # 16 steps per bar
    "house": ("x...x...x...x...", "....x.......x...", "..x...x...x...x."),
    "techno": ("x...x...x...x...", "....x.......x...", "..x...x...x...x."),
    "hiphop": ("x.....x.x.......", "....x.......x...", "x.x.x.x.x.x.x.x."),
    "lofi": ("x......x..x.....", "....x.......x...", "x.x.x.x.x.x.x.x."),
    "rock": ("x.......x...x...", "....x.......x...", "x.x.x.x.x.x.x.x."),
    "default": ("x.......x.......", "....x.......x...", "x.x.x.x.x.x.x.x."),
}
CHORD_RE = re.compile(r"^([A-G])(#|b)?(maj7|m7|add9|dim|aug|sus4|m|7)?$")


# ---------------------------------------------------------------- SMF writer
def _vlq(n: int) -> bytes:
    out = [n & 0x7F]
    n >>= 7
    while n:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    return bytes(reversed(out))


def _assemble(events: list[tuple[int, bytes]]) -> bytes:
    body = bytearray()
    last = 0
    for tick, data in sorted(events, key=lambda e: e[0]):
        body += _vlq(max(0, tick - last))
        body += data
        last = tick
    return b"MTrk" + len(body).to_bytes(4, "big") + bytes(body)


def _note(events, tick, dur, channel, pitch, velocity):
    events.append((tick, bytes([0x90 | channel, pitch, velocity])))
    events.append((tick + dur, bytes([0x80 | channel, pitch, 0])))


def build_midi(track_events: list[list[tuple[int, bytes]]], tempo_bpm: int) -> bytes:
    track_name = b"Nyx MIDI Lab"
    conductor = [
        (0, b"\xff\x03" + _vlq(len(track_name)) + track_name),
        (0, b"\xff\x58\x04\x04\x02\x18\x08"),
        (0, b"\xff\x51\x03" + int(60_000_000 / max(1, tempo_bpm)).to_bytes(3, "big")),
    ]
    tracks = [conductor] + track_events
    header = (b"MThd" + (6).to_bytes(4, "big") + (1).to_bytes(2, "big")
              + len(tracks).to_bytes(2, "big") + PPQ.to_bytes(2, "big"))
    return header + b"".join(_assemble(t) for t in tracks)


# ---------------------------------------------------------------- SMF reader
def _read_vlq(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    while True:
        byte = data[pos]
        pos += 1
        value = (value << 7) | (byte & 0x7F)
        if not byte & 0x80:
            return value, pos


def inspect_midi(path: Path) -> dict:
    data = Path(path).read_bytes()
    if data[:4] != b"MThd":
        raise ValueError("not a MIDI file (missing MThd)")
    fmt = int.from_bytes(data[8:10], "big")
    ntrks = int.from_bytes(data[10:12], "big")
    ppq = int.from_bytes(data[12:14], "big") or 480
    pos, tracks, tempo_us = 14, [], 500_000
    for _ in range(ntrks):
        if data[pos:pos + 4] != b"MTrk":
            break
        end = pos + 8 + int.from_bytes(data[pos + 4:pos + 8], "big")
        pos += 8
        tick, status, notes, pitches, channels = 0, 0, 0, [], set()
        while pos < end:
            delta, pos = _read_vlq(data, pos)
            tick += delta
            byte = data[pos]
            if byte & 0x80:
                status = byte
                pos += 1
            if status == 0xFF:
                meta, pos = data[pos], pos + 1
                length, pos = _read_vlq(data, pos)
                if meta == 0x51 and length == 3:
                    tempo_us = int.from_bytes(data[pos:pos + 3], "big")
                pos += length
                continue
            kind = status & 0xF0
            if kind in (0xC0, 0xD0):
                pos += 1
                continue
            if kind == 0x90 and data[pos + 1] > 0:
                notes += 1
                pitches.append(data[pos])
                channels.add(status & 0x0F)
            pos += 2
        tracks.append({"notes": notes,
                       "pitch_min": min(pitches) if pitches else None,
                       "pitch_max": max(pitches) if pitches else None,
                       "channels": sorted(channels)})
        pos = end
    return {"path": str(path), "name": Path(path).name, "format": fmt, "ppq": ppq,
            "tempo_bpm": round(60_000_000 / tempo_us) if tempo_us else None,
            "tracks": tracks, "total_notes": sum(t["notes"] for t in tracks)}


# ---------------------------------------------------------------- composition
def _pc_of(root: str) -> int:
    m = re.match(r"^([A-G])(#|b)?", str(root or "C").strip())
    if not m:
        return 0
    pc = NOTE_PC[m.group(1)]
    if m.group(2) == "#":
        pc += 1
    elif m.group(2) == "b":
        pc -= 1
    return pc % 12


def _parse_progression(text: str, tonic_pc: int) -> list[tuple[int, str, str]] | None:
    tokens = [t for t in re.split(r"[\s,]+", str(text or "").strip()) if t]
    if not tokens:
        return None
    out = []
    for tok in tokens:
        m = CHORD_RE.match(tok)
        if not m:
            return None
        pc = _pc_of(tok)
        quality = m.group(3) or ""
        name = tok
        out.append((pc, quality, name))
    return out or None


def _chord_root_midi(pc: int, base: int) -> int:
    midi = base + pc
    while midi > base + 11:
        midi -= 12
    while midi < base:
        midi += 12
    return midi


def generate(params: dict, music_dir: Path | None = None) -> dict:
    params = params or {}
    prompt = str(params.get("prompt") or "")
    style = str(params.get("style") or "").strip().lower()
    mood = str(params.get("mood") or MOOD_BY_STYLE.get(style, "chill")).strip().lower()
    if mood not in PROGRESSIONS:
        mood = "chill"
    tonic_pc = _pc_of(str(params.get("key") or params.get("root") or "C"))
    mode = str(params.get("mode") or ("minor" if mood in MINOR_MOODS else "major")).lower()
    if mode not in SCALES:
        mode = "minor" if mood in MINOR_MOODS else "major"
    tempo = int(params.get("tempo") or {"chill": 84, "lofi": 76, "dark": 96,
                                        "energetic": 122, "happy": 104, "epic": 100}.get(mood, 92))
    tempo = max(40, min(240, tempo))
    bars = max(1, min(64, int(params.get("bars") or 8)))
    density = max(0.05, min(1.0, float(params.get("density") or 0.55)))
    parts = str(params.get("parts") or "full").lower()
    seed_src = f"{prompt}|{style}|{mood}|{tonic_pc}|{mode}|{params.get('seed') or ''}"
    seed = int(hashlib.sha256(seed_src.encode("utf-8")).hexdigest()[:8], 16)
    rng = random.Random(seed)

    explicit = _parse_progression(str(params.get("progression") or ""), tonic_pc)
    if explicit:
        chords = explicit
    else:
        chords = [((tonic_pc + off) % 12, q, f"+{off}:{q or 'maj'}")
                  for off, q in PROGRESSIONS[mood]]
    scale_pcs = {(tonic_pc + iv) % 12 for iv in SCALES[mode]}
    bar_ticks = PPQ * 4
    eighth = PPQ // 2
    kick_s, snare_s, hat_s = DRUM_PATTERNS.get(style, DRUM_PATTERNS["default"])

    pad: list[tuple[int, bytes]] = []
    bass: list[tuple[int, bytes]] = []
    melody: list[tuple[int, bytes]] = []
    drums: list[tuple[int, bytes]] = []
    walk = 0
    chord_names = []
    for bar in range(bars):
        pc, quality, name = chords[bar % len(chords)]
        chord_names.append(name)
        tones = CHORD_QUALITIES.get(quality, (0, 4, 7))
        root = _chord_root_midi(pc, 48)
        base = bar * bar_ticks
        if parts in ("full", "chords"):
            for iv in tones:
                _note(pad, base, bar_ticks - 12, 1, root + iv, 52)
            bass_root = _chord_root_midi(pc, 36)
            for step in range(8):
                if style in ("house", "techno", "edm") and step % 2 == 0:
                    continue
                if step % 2 == 1 and rng.random() < 0.25:
                    continue
                pitch = bass_root + (12 if step == 6 and rng.random() < 0.4 else 0)
                _note(bass, base + step * eighth, eighth - 20, 2, pitch, 88)
        if parts in ("full", "melody"):
            pool = sorted({p for p in range(60, 85)
                           if p % 12 in scale_pcs or (p - root) % 12 in tones})
            if pool:
                walk = max(0, min(len(pool) - 1, walk + rng.randint(2, 5)))
                for step in range(8):
                    if rng.random() > density:
                        continue
                    walk = max(0, min(len(pool) - 1, walk + rng.choice((-2, -1, -1, 0, 1, 1, 2))))
                    _note(melody, base + step * eighth, eighth + rng.randint(0, eighth // 2),
                          0, pool[walk], rng.randint(68, 104))
            for step16 in range(16):
                tick = base + step16 * (PPQ // 4)
                if kick_s[step16] == "x":
                    _note(drums, tick, 40, 9, 36, 112)
                if snare_s[step16] == "x":
                    _note(drums, tick, 40, 9, 38, 104)
                if hat_s[step16] == "x":
                    _note(drums, tick, 30, 9, 42, 72)
    track_events = [t for t in (pad, melody, bass, drums) if t]
    data = build_midi(track_events, tempo)
    out_dir = Path(music_dir) if music_dir else READY_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_name = Path(str(params.get("output_name") or "nyx-song")).name
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", Path(raw_name).stem).strip("-") or "nyx-song"
    target = out_dir / f"{stem}.mid"
    target.write_bytes(data)
    info = inspect_midi(target)
    return {"ok": True, "status": "ok", "path": str(target), "name": target.name,
            "style": style or "chill", "mood": mood, "mode": mode, "tempo": tempo,
            "bars": bars, "seed": seed, "chords": chord_names,
            "total_notes": info["total_notes"], "tracks": len(info["tracks"]),
            "message": f"Wrote {target.name}: {bars} bars, {mood}/{mode}, "
                       f"{info['total_notes']} notes over {len(chord_names)} chord slots "
                       f"({', '.join(dict.fromkeys(chord_names))})."}


def audio_to_midi(params: dict, music_dir: Path | None = None) -> dict:
    params = params or {}
    audio = Path(str(params.get("audio_path") or "")).expanduser()
    if not audio.is_absolute():
        audio = ROOT / audio
    if not audio.exists():
        return {"ok": False, "status": "not_found",
                "message": f"No audio file at {audio}. Pass a path under the Nyx folder."}
    exe = shutil.which("basic-pitch")
    have_module = importlib.util.find_spec("basic_pitch") is not None
    if not exe and not have_module:
        return {"ok": False, "status": "basic_pitch_missing",
                "message": "Audio-to-MIDI needs Spotify Basic Pitch. Install it with "
                           "'uvx --from basic-pitch basic-pitch --help' once (or pip install "
                           "basic-pitch), then ask again. Melody generation works without it."}
    out_dir = Path(music_dir) if music_dir else READY_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    before = {p: p.stat().st_mtime for p in out_dir.glob("*.mid")}
    cmd = [exe] if exe else [sys.executable, "-m", "basic_pitch"]
    try:
        proc = subprocess.run([*cmd, str(out_dir), str(audio)], capture_output=True,
                              text=True, timeout=900)
    except Exception as exc:
        return {"ok": False, "status": "transcribe_failed",
                "message": f"basic-pitch failed to start: {type(exc).__name__}: {exc}"}
    fresh = [p for p in out_dir.glob("*.mid")
             if p not in before or p.stat().st_mtime > before[p]]
    if proc.returncode != 0 or not fresh:
        tail = ((proc.stderr or "") + (proc.stdout or ""))[-400:]
        return {"ok": False, "status": "transcribe_failed",
                "message": f"basic-pitch produced no MIDI (exit {proc.returncode}): {tail}"}
    target = max(fresh, key=lambda p: p.stat().st_mtime)
    info = inspect_midi(target)
    return {"ok": True, "status": "ok", "path": str(target), "name": target.name,
            "total_notes": info["total_notes"],
            "message": f"Transcribed {audio.name} to {target.name}: {info['total_notes']} notes."}


# ---------------------------------------------------------------- MCP server
TOOLS = [
    {"name": "midi_generate",
     "description": "Generate a MIDI file: chord pad, melody, bass and drums from a text prompt, "
                    "style (house/techno/hiphop/lofi/rock/pop/ambient), mood, key, tempo, bars. "
                    "Deterministic for the same prompt+seed. Writes a .mid you can open in FL Studio.",
     "inputSchema": {"type": "object", "properties": {
         "prompt": {"type": "string", "description": "Text description, also seeds the randomness"},
         "style": {"type": "string"}, "mood": {"type": "string",
             "description": "chill|happy|energetic|dark|lofi|epic"},
         "key": {"type": "string", "description": "Root note, e.g. A, C#, Bb"},
         "mode": {"type": "string", "description": "major|minor|dorian|mixolydian|pentatonic_minor"},
         "progression": {"type": "string", "description": "Explicit chords, e.g. 'Am F C G'"},
         "tempo": {"type": "integer"}, "bars": {"type": "integer"},
         "density": {"type": "number"}, "parts": {"type": "string",
             "description": "full|chords|melody"},
         "seed": {"type": "integer"}, "output_name": {"type": "string"}},
         "required": []}},
    {"name": "midi_chords",
     "description": "Generate just a chord progression with bass (pad + bass pattern) as .mid, "
                    "e.g. progression 'Am F C G' in A minor at 90 BPM.",
     "inputSchema": {"type": "object", "properties": {
         "progression": {"type": "string"}, "key": {"type": "string"},
         "tempo": {"type": "integer"}, "bars": {"type": "integer"},
         "output_name": {"type": "string"}}, "required": ["progression"]}},
    {"name": "midi_inspect",
     "description": "Inspect a .mid file: tracks, note counts, pitch range, tempo.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string"}}, "required": ["path"]}},
    {"name": "audio_to_midi",
     "description": "Transcribe an audio file (mp3/wav; a sung or hummed melody works) to a .mid "
                    "file with Spotify Basic Pitch, when installed.",
     "inputSchema": {"type": "object", "properties": {
         "audio_path": {"type": "string"}}, "required": ["audio_path"]}},
]


def _call_tool(name: str, args: dict) -> dict:
    args = args if isinstance(args, dict) else {}
    if name == "midi_generate":
        return generate(args)
    if name == "midi_chords":
        return generate({**args, "parts": "chords"})
    if name == "midi_inspect":
        path = Path(str(args.get("path") or "")).expanduser()
        if not path.is_absolute():
            path = ROOT / path
        try:
            path.resolve().relative_to(ROOT.resolve())
        except ValueError:
            return {"ok": False, "status": "outside_root",
                    "message": "Refusing to read a MIDI file outside the Nyx folder."}
        if not path.exists():
            return {"ok": False, "status": "not_found", "message": f"No file at {path}."}
        info = inspect_midi(path)
        return {"ok": True, "status": "ok", **info}
    if name == "audio_to_midi":
        return audio_to_midi(args)
    return {"ok": False, "status": "unknown_tool", "message": f"Unknown tool {name!r}."}


def handle_message(msg: dict) -> dict | None:
    """One MCP JSON-RPC message in, response out (None for notifications)."""
    if not isinstance(msg, dict):
        return None
    method = msg.get("method") or ""
    ident = msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05",
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": "nyx-midi-lab", "version": "1.0"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name = str(params.get("name") or "")
        try:
            out = _call_tool(name, params.get("arguments") or {})
        except Exception as exc:
            out = {"ok": False, "status": "error",
                   "message": f"{type(exc).__name__}: {exc}"}
        result = {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
                  "isError": not out.get("ok", True)}
    elif method.startswith("notifications/"):
        return None
    else:
        if ident is None:
            return None
        return {"jsonrpc": "2.0", "id": ident,
                "error": {"code": -32601, "message": f"Method not found: {method}"}}
    if ident is None:
        return None
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        resp = handle_message(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
