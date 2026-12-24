"""Outbound model boundary. Audit metadata only; never serialize request/response bodies."""
import json
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path


LIVE = "gemini-4-live"
HYDROGEN = "gemini-4-hydrogen"
LIVE1 = "gemini-live-1"
AUDIT = (Path(__file__).resolve().parents[1] / "results") / "model-audit.jsonl"
SETTINGS = (Path(__file__).resolve().parents[1] / "results") / "settings.json"
PROVIDER_KEYS = {
    "google": ("GEMINI_API_KEY", "Nyx/Gemini"),
    "openai": ("OPENAI_API_KEY", "Nyx/OpenAI"),
    "xai": ("XAI_API_KEY", "Nyx/xAI"),
}


class Audit:
    def __init__(self, model, purpose, provider="google"):
        pattern = (r"gemini-[a-z0-9.-]{1,72}" if provider == "google"
                   else r"[a-zA-Z0-9_.:/-]{1,100}")
        safe = (isinstance(model, str) and re.fullmatch(pattern, model)
                and not model.startswith(("AIza", "sk-", "xai-", "http")))
        self.fields = dict(provider=provider, model=model if safe else "[invalid]",
                           purpose=purpose, session=uuid.uuid4().hex)

    def record(self, event):
        row = dict(self.fields, utc=datetime.now(timezone.utc).isoformat(timespec="milliseconds"), event=event)
        AUDIT.parent.mkdir(exist_ok=True)
        with AUDIT.open("a", encoding="utf8") as out:
            out.write(json.dumps(row, separators=(",", ":")) + "\n")


def selected_provider(purpose="voice"):
    # The HUD setting is explicitly a speech-to-speech provider. Typed tasks must
    # continue to use Gemini Live even when OpenAI/Grok is selected for the mic.
    if purpose != "voice":
        return "google"
    try:
        value = json.loads(SETTINGS.read_text(encoding="utf-8")).get("voice_provider", "google")
    except (OSError, ValueError, AttributeError):
        value = "google"
    aliases = {
        "Gemini Live": "google", "Google": "google", "google": "google",
        "OpenAI Realtime": "openai", "OpenAI": "openai", "openai": "openai",
        "Grok Voice": "xai", "xAI": "xai", "xai": "xai",
    }
    return aliases.get(str(value), "google")


def api_key(provider):
    env_name, target = PROVIDER_KEYS[provider]
    aliases = (env_name, "GOOGLE_API_KEY") if provider == "google" else (env_name,)
    for name in aliases:
        value = os.environ.get(name, "").strip()
        if value:
            return value

    # Use Nyx's common resolver so the Brain auto-detection and the actual
    # connection read exactly the same Credential Manager/.secrets sources.
    # This avoids a false "no key" mode when one reader can see the saved key
    # but a second reader cannot decode it.
    try:
        from api_brain import find_api_key
        for name in aliases:
            value = find_api_key(name)
            if value:
                return value.strip()
    except Exception:
        pass

    # Keep compatibility with older portable installs if api_brain is unavailable.
    try:
        import win32cred
        entry = win32cred.CredRead(target, win32cred.CRED_TYPE_GENERIC)
        blob = entry.get("CredentialBlob", "")
        if isinstance(blob, bytes):
            return blob.decode("utf-16-le").strip()
        return str(blob).strip()
    except Exception:
        return ""


def authorize(model, purpose, *, reasoning=False):
    allowed = model == LIVE or (model == LIVE1 and os.getenv("NYX_ALLOW_LIVE1") == "1")
    if model in ("gpt-realtime-2.1", "grok-voice-latest", "grok-voice-3.0"):
        allowed = purpose in ("chat", "voice")
    if reasoning:
        allowed = (model == HYDROGEN and purpose == "mergebench"
                   and os.getenv("NYX_ALLOW_HYDROGEN") == "1")
    if not allowed:
        Audit(model, purpose).record("blocked")
        raise PermissionError("This cloud model is not enabled for the requested Nyx mode.")


class LiveSession:
    def __init__(self, session, audit):
        self.session = session
        self.audit = audit

    def receive(self):
        return self.session.receive()

    async def send_realtime_input(self, **kwargs):
        kind = next((key for key in ("video", "audio", "text") if key in kwargs), "other")
        self.audit.record("send." + kind)
        await self.session.send_realtime_input(**kwargs)

    async def send_client_content(self, **kwargs):
        self.audit.record("send.turn")
        await self.session.send_client_content(**kwargs)

    async def send_tool_response(self, **kwargs):
        self.audit.record("send.tool_response")
        await self.session.send_tool_response(**kwargs)


@asynccontextmanager
async def connect(client, purpose, config, *, model=LIVE):
    authorize(model, purpose)
    audit = Audit(model, purpose)
    audit.record("connect")
    try:
        async with client.live.connect(model=model, config=config) as session:
            audit.record("connected")
            yield LiveSession(session, audit)
    finally:
        audit.record("ended")


@asynccontextmanager
async def connect_selected(config, *, model=LIVE, purpose="chat"):
    """Connect using the Voice AI choice saved by the Nyx bar."""
    authorize(model, purpose)
    provider = selected_provider(purpose)
    if provider == "google":
        from google import genai
        key = api_key("google")
        if not key:
            raise RuntimeError("Gemini API key is missing. Add it in /settings or rerun the installer.")
        audit = Audit(model, purpose, "google")
        audit.record("connect")
        try:
            async with genai.Client(api_key=key).aio as client:
                async with client.live.connect(model=model, config=config) as session:
                    audit.record("connected")
                    yield LiveSession(session, audit)
        finally:
            audit.record("ended")
        return

    from realtime_provider import PROVIDERS, RealtimeSession
    spec = PROVIDERS[provider]
    selected_model = spec["model"] if model == LIVE else model
    authorize(selected_model, purpose)
    key = api_key(provider)
    if not key:
        label = "OpenAI" if provider == "openai" else "xAI"
        raise RuntimeError(f"{label} API key is missing. Add it in /settings or rerun the installer.")
    audit = Audit(selected_model, purpose, provider)
    audit.record("connect")
    try:
        session = await RealtimeSession.open(provider, key, config, model=selected_model)
        audit.record("connected")
        yield LiveSession(session, audit)
    finally:
        audit.record("ended")
        if "session" in locals():
            await session.close()


async def generate_hydrogen(client, *, contents, config):
    authorize(HYDROGEN, "mergebench", reasoning=True)
    audit = Audit(HYDROGEN, "mergebench")
    audit.record("generate_content")
    result = await client.models.generate_content(model=HYDROGEN, contents=contents, config=config)
    audit.record("completed")
    return result
