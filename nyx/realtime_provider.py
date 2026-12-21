"""OpenAI-compatible speech-to-speech transports for Nyx.

Both OpenAI Realtime and xAI Grok Voice expose an event-based WebSocket API.
This adapter presents the small Gemini Live session surface consumed by
StreamAgent, so the desktop execution/audio pipeline stays provider-neutral.
"""
from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from urllib.parse import quote

import numpy as np
import websockets


PROVIDERS = {
    "openai": {
        "url": "wss://api.openai.com/v1/realtime",
        "model": "gpt-realtime-2.1",
        "voice": "marin",
    },
    "xai": {
        "url": "wss://api.grok.com/v1/realtime",
        "model": "grok-voice-latest",
        "voice": "eve",
    },
}


def _get(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _openai_schema(value):
    """Google GenAI uses uppercase schema types; OpenAI Realtime expects JSON Schema."""
    if isinstance(value, list):
        return [_openai_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, item in value.items():
        if key == "type" and isinstance(item, str):
            out[key] = item.lower()
        else:
            out[key] = _openai_schema(item)
    return out


def _declarations(config):
    tools = []
    for group in config.get("tools") or []:
        for decl in group.get("function_declarations") or []:
            tools.append({
                "type": "function",
                "name": decl["name"],
                "description": decl.get("description", ""),
                "parameters": _openai_schema(decl.get("parameters") or {"type": "object", "properties": {}}),
            })
    return tools


def build_session_update(provider: str, config: dict, *, model: str | None = None) -> dict:
    spec = PROVIDERS[provider]
    instruction = config.get("system_instruction") or ""
    if not isinstance(instruction, str):
        instruction = str(instruction)
    voice = spec["voice"]
    picked = ((config.get("speech_config") or {}).get("voice_config") or {}).get(
        "prebuilt_voice_config", {}).get("voice_name")
    if provider == "openai" and picked in {
        "alloy", "ash", "ballad", "coral", "echo", "sage", "shimmer", "verse", "marin", "cedar"
    }:
        voice = picked

    if provider == "xai":
        # xAI's Realtime schema places turn_detection beside audio, unlike OpenAI GA.
        session = {
            "voice": voice,
            "instructions": instruction,
            "turn_detection": {"type": "server_vad"},
            "audio": {
                "input": {"format": {"type": "audio/pcm", "rate": 24000},
                          "transcription": {"model": "grok-transcribe"}},
                "output": {"format": {"type": "audio/pcm", "rate": 24000}},
            },
        }
    else:
        session = {
            "type": "realtime",
            "instructions": instruction,
            "output_modalities": ["audio"],
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": 24000},
                    "transcription": {"model": "gpt-realtime-whisper"},
                    "turn_detection": {
                        "type": "server_vad",
                        "silence_duration_ms": 600,
                        "prefix_padding_ms": 320,
                        "create_response": True,
                        "interrupt_response": True,
                    },
                },
                "output": {
                    "format": {"type": "audio/pcm", "rate": 24000},
                    "voice": voice,
                },
            },
        }
    tools = _declarations(config)
    if tools:
        session["tools"] = tools
        session["tool_choice"] = "auto"
    return {"type": "session.update", "session": session}

def _pcm16_resample(data: bytes, source_rate: int, target_rate: int = 24000) -> bytes:
    if source_rate == target_rate or not data:
        return data
    samples = np.frombuffer(data, dtype=np.int16)
    if not samples.size:
        return data
    count = max(1, round(samples.size * target_rate / source_rate))
    positions = np.linspace(0, samples.size - 1, count)
    converted = np.interp(positions, np.arange(samples.size), samples.astype(np.float32))
    return np.clip(converted, -32768, 32767).astype(np.int16).tobytes()


class RealtimeSession:
    """Gemini-Live-shaped facade over OpenAI/xAI Realtime WebSockets."""

    def __init__(self, ws, provider: str):
        self.ws = ws
        self.provider = provider
        self.queue: asyncio.Queue = asyncio.Queue()
        self.reader = asyncio.create_task(self._read())
        self.closed = False
        self._response_has_tool_call = False
        self._pending_tool_calls = []
        self._last_input_transcript = ""

    @classmethod
    async def open(cls, provider: str, api_key: str, config: dict, *, model: str | None = None):
        spec = PROVIDERS[provider]
        selected_model = model or spec["model"]
        url = spec["url"] + "?model=" + quote(selected_model, safe="-._")
        ws = await websockets.connect(
            url,
            additional_headers={"Authorization": f"Bearer {api_key}"},
            open_timeout=20,
            ping_interval=20,
            ping_timeout=20,
            max_size=16 * 1024 * 1024,
        )
        session = cls(ws, provider)
        await session._send(build_session_update(provider, config, model=selected_model))
        return session

    async def _send(self, event: dict):
        await self.ws.send(json.dumps(event, separators=(",", ":")))

    async def _read(self):
        try:
            async for raw in self.ws:
                event = json.loads(raw)
                kind = event.get("type", "")
                if kind == "error":
                    err = event.get("error") or {}
                    await self.queue.put(RuntimeError(err.get("message") or "Realtime provider error"))
                elif kind == "input_audio_buffer.speech_started":
                    self._last_input_transcript = ""
                    await self.queue.put(SimpleNamespace(
                        server_content=SimpleNamespace(interrupted=True), data=None, tool_call=None))
                elif kind in ("conversation.item.input_audio_transcription.completed",
                               "conversation.item.input_audio_transcription.updated"):
                    transcript = event.get("transcript") or ""
                    if kind.endswith(".updated"):
                        previous = self._last_input_transcript
                        text = transcript[len(previous):] if transcript.startswith(previous) else transcript
                        self._last_input_transcript = transcript
                    else:
                        text = transcript
                        self._last_input_transcript = ""
                    if text:
                        await self.queue.put(SimpleNamespace(
                        server_content=SimpleNamespace(
                            input_transcription=SimpleNamespace(text=text),
                            output_transcription=None, interrupted=False, turn_complete=False),
                        data=None, tool_call=None))
                elif kind in ("response.output_audio_transcript.delta", "response.audio_transcript.delta", "response.output_text.delta"):
                    text = event.get("delta") or ""
                    if text:
                        await self.queue.put(SimpleNamespace(
                            server_content=SimpleNamespace(
                                input_transcription=None,
                                output_transcription=SimpleNamespace(text=text),
                                interrupted=False, turn_complete=False),
                            data=None, tool_call=None))
                elif kind in ("response.output_audio.delta", "response.audio.delta"):
                    chunk = event.get("delta") or ""
                    if chunk:
                        await self.queue.put(SimpleNamespace(
                            server_content=None, data=base64.b64decode(chunk), tool_call=None))
                elif kind == "response.function_call_arguments.done":
                    self._response_has_tool_call = True
                    try:
                        args = json.loads(event.get("arguments") or "{}")
                    except ValueError:
                        args = {}
                    call = SimpleNamespace(
                        id=event.get("call_id") or event.get("item_id") or "",
                        name=event.get("name") or "",
                        args=args,
                    )
                    self._pending_tool_calls.append(call)
                elif kind == "response.done":
                    has_tool_call = self._response_has_tool_call
                    self._response_has_tool_call = False
                    if has_tool_call:
                        calls, self._pending_tool_calls = self._pending_tool_calls, []
                        await self.queue.put(SimpleNamespace(
                            server_content=None, data=None,
                            tool_call=SimpleNamespace(function_calls=calls)))
                    else:
                        await self.queue.put(SimpleNamespace(
                            server_content=SimpleNamespace(
                                input_transcription=None, output_transcription=None,
                                interrupted=False, turn_complete=True),
                            data=None, tool_call=None))
            await self.queue.put(StopAsyncIteration())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self.queue.put(exc)

    async def receive(self):
        while True:
            item = await self.queue.get()
            if isinstance(item, StopAsyncIteration):
                return
            if isinstance(item, Exception):
                raise item
            yield item

    async def send_realtime_input(self, **kwargs):
        if "audio" in kwargs:
            audio = kwargs["audio"]
            data = audio.get("data", b"")
            mime = audio.get("mime_type", "")
            rate = 16000 if "16000" in mime else 24000
            pcm = _pcm16_resample(data, rate, 24000)
            await self._send({
                "type": "input_audio_buffer.append",
                "audio": base64.b64encode(pcm).decode("ascii"),
            })
        if "text" in kwargs:
            await self._send({
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": kwargs["text"]}]},
            })
            await self._send({"type": "response.create"})
        if "video" in kwargs:
            frame = kwargs["video"].get("data", b"")
            encoded = base64.b64encode(frame).decode("ascii")
            await self._send({
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "user", "content": [{
                    "type": "input_image", "image_url": "data:image/jpeg;base64," + encoded,
                    "detail": "high",
                }]},
            })

    async def send_client_content(self, **kwargs):
        turns = kwargs.get("turns") or {}
        parts = _get(turns, "parts", []) or []
        text = " ".join(str(_get(part, "text", "")) for part in parts if _get(part, "text"))
        if text:
            await self._send({
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": text}]},
            })
            if kwargs.get("turn_complete", True):
                await self._send({"type": "response.create"})

    async def send_tool_response(self, **kwargs):
        for result in kwargs.get("function_responses") or []:
            await self._send({
                "type": "conversation.item.create",
                "item": {
                    "type": "function_call_output",
                    "call_id": result.get("id", ""),
                    "output": json.dumps(result.get("response") or {}, ensure_ascii=False),
                },
            })
        await self._send({"type": "response.create"})

    async def close(self):
        if self.closed:
            return
        self.closed = True
        self.reader.cancel()
        try:
            await self.reader
        except asyncio.CancelledError:
            pass
        await self.ws.close()
