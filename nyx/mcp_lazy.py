"""Lazy MCP plugin manager: Nyx as an MCP client for external servers.

The catalog lives in ``mcp_registry.json`` next to this file. Nothing is
installed or started at Nyx startup: each plugin carries a status in the
user config (``%LOCALAPPDATA%/Nyx/mcp_config.json`` on Windows, overridable
with ``NYX_MCP_CONFIG``) — ``not_installed``, ``installing``,
``installed_disabled`` or ``active``. Only ``active`` servers are ever
launched, and only their tools are handed to the model as function
declarations, so an unused catalog costs no context and no voice latency.

Entry points:
- the ``manage_mcp_plugin`` model tool (wired in v2_stream): install/enable/
  disable/call/status, with the agent's Safety barrier (``_confirm``) gating
  dangerous plugins — the model cannot self-approve;
- the HUD ``/settings`` MCP section, which shells out to this file's CLI
  (``--status-json`` to list, ``install|enable|disable <id> [--yes]`` to act;
  the operator's physical click in the bar is the confirmation there);
- ``active_declarations()`` for session setup.

Stdlib-only on purpose: it must import and test anywhere, including before
the Windows-only agent stack exists.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
REGISTRY_PATH = HERE / "mcp_registry.json"

NOT_INSTALLED = "not_installed"
INSTALLING = "installing"
INSTALLED_DISABLED = "installed_disabled"
ACTIVE = "active"
STATUSES = (NOT_INSTALLED, INSTALLING, INSTALLED_DISABLED, ACTIVE)

INSTALL_TIMEOUT_S = 300.0
REQUEST_TIMEOUT_S = 30.0

MANAGE_TOOL = {
    "name": "manage_mcp_plugin",
    "description": (
        "Install, enable, disable, inspect or call an external MCP plugin by id. "
        "Catalog: blender, meshy, rodin, comfyui, ffmpeg, nyx-midi, fl-studio, desktop-commander, "
        "playwright, youtube-transcript, server-memory, context7, github. Music: 'nyx-midi' is a "
        "built-in local MIDI studio (generate .mid songs/parts, inspect MIDI, transcribe audio); "
        "'fl-studio' drives FL Studio itself (needs FL Studio running with a loopMIDI port). "
        "Use this when the user asks to "
        "connect or download a program or plugin ('connect Blender', 'download the FFmpeg "
        "plugin', 'turn on screenshot automation'): action 'install' downloads it in the "
        "background, 'enable' also activates it. Newly enabled tools are declared as "
        "mcp_<plugin>_<tool> from the next session; in THIS session use action 'call' with "
        "tool and a JSON-string arguments here. Dangerous plugins (desktop-commander, "
        "playwright) pause for the user's own approval before they run — never retry around it."
    ),
    "parameters": {"type": "OBJECT", "required": ["plugin_id", "action"], "properties": {
        "plugin_id": {"type": "STRING",
                      "description": "Plugin id from the catalog, e.g. 'blender' or 'ffmpeg'."},
        "action": {"type": "STRING",
                   "description": "install | enable | disable | call | status"},
        "tool": {"type": "STRING", "description": "Tool name on that plugin, for action 'call'."},
        "arguments": {"type": "STRING",
                      "description": "JSON object as a string, for action 'call' (e.g. '{\"path\": \"a.mp4\"}')."},
    }},
}


def user_config_path(root: Path | None = None) -> Path:
    """%LOCALAPPDATA%/Nyx/mcp_config.json; dev fallback: <root>/results/mcp_config.json."""
    env = os.environ.get("NYX_MCP_CONFIG")
    if env:
        return Path(env)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "Nyx" / "mcp_config.json"
    return (root or ROOT) / "results" / "mcp_config.json"


def load_registry(path: Path | None = None) -> list[dict]:
    data = json.loads((path or REGISTRY_PATH).read_text(encoding="utf-8"))
    plugins = data.get("plugins") if isinstance(data, dict) else data
    out = []
    for entry in plugins or []:
        if not isinstance(entry, dict) or not entry.get("id") or not entry.get("command"):
            continue
        entry = dict(entry)
        entry.setdefault("install_command", list(entry["command"]) + ["--help"])
        entry.setdefault("dangerous", False)
        entry.setdefault("env", {})
        out.append(entry)
    return out


def _get(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def decl_name(plugin_id: str, tool_name: str) -> str:
    """Gemini-safe function name for a plugin tool: mcp_<plugin>_<tool>."""
    clean = re.sub(r"[^A-Za-z0-9_]", "_", f"mcp_{plugin_id}_{tool_name}").strip("_")
    return clean[:64] or "mcp_tool"


def _gemini_schema(value):
    """MCP tools carry JSON Schema (lowercase types); Gemini declarations use uppercase."""
    if isinstance(value, list):
        return [_gemini_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, item in value.items():
        if key == "type" and isinstance(item, str) and item.isalpha():
            out[key] = item.upper()
        else:
            out[key] = _gemini_schema(item)
    return out


def _default_runner(cmd: list, timeout: float, env: dict | None = None):
    """Run an install command; returns (returncode, tail of output)."""
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=timeout, env=env)
        return proc.returncode, ((proc.stdout or "") + (proc.stderr or ""))[-500:]
    except subprocess.TimeoutExpired:
        return 124, f"install timed out after {timeout:.0f}s: {' '.join(cmd[:3])}"
    except OSError as exc:
        return 127, f"{type(exc).__name__}: {' '.join(cmd[:2])} not runnable ({exc})"


class StdioMcpSession:
    """Minimal MCP client over stdio JSON-RPC (initialize, tools/list, tools/call)."""

    def __init__(self, command: list, env: dict | None = None, cwd: str | None = None):
        self.proc = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, bufsize=1, env=env, cwd=cwd)
        self._queue: "queue.SimpleQueue[str]" = queue.SimpleQueue()
        self._next_id = 1
        self._lock = threading.Lock()
        self._ready = False
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self):
        try:
            assert self.proc.stdout is not None
            for line in self.proc.stdout:
                self._queue.put(line)
        except Exception:
            pass
        finally:
            self._queue.put("")

    def _request(self, method: str, params: dict | None = None, timeout: float = REQUEST_TIMEOUT_S):
        with self._lock:
            ident = self._next_id
            self._next_id += 1
            payload = {"jsonrpc": "2.0", "id": ident, "method": method}
            if params is not None:
                payload["params"] = params
            assert self.proc.stdin is not None
            self.proc.stdin.write(json.dumps(payload) + "\n")
            self.proc.stdin.flush()
            deadline = time.monotonic() + timeout
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"MCP {method} timed out after {timeout:.0f}s")
                try:
                    line = self._queue.get(timeout=left)
                except Exception as exc:  # queue.Empty
                    raise TimeoutError(f"MCP {method} timed out after {timeout:.0f}s") from exc
                if not line:
                    raise RuntimeError(f"MCP server closed the connection during {method}")
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("id") != ident:
                    continue  # notification or stray reply; keep waiting for ours
                if "error" in msg and msg["error"]:
                    raise RuntimeError(f"MCP {method} failed: {msg['error']}")
                return msg.get("result") or {}

    def _notify(self, method: str, params: dict | None = None) -> None:
        payload = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def _initialize(self) -> None:
        if self._ready:
            return
        self._request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "Nyx", "version": "0.1"},
        })
        self._notify("notifications/initialized")
        self._ready = True

    def list_tools(self) -> list[dict]:
        self._initialize()
        result = self._request("tools/list", {}, timeout=10.0)
        return [t for t in (result.get("tools") or []) if isinstance(t, dict) and t.get("name")]

    def call_tool(self, name: str, arguments: dict | None = None) -> str:
        self._initialize()
        result = self._request("tools/call", {"name": name, "arguments": arguments or {}})
        texts = [str(_get(c, "text", "")) for c in (result.get("content") or [])
                 if _get(c, "text")]
        if texts:
            return "\n".join(texts)[:8000]
        return json.dumps(result, ensure_ascii=False)[:8000]

    def close(self) -> None:
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3)
                except Exception:
                    self.proc.kill()
        except Exception:
            pass


def _default_connector(entry: dict) -> StdioMcpSession:
    env = {**os.environ, **{str(k): str(v) for k, v in (entry.get("env") or {}).items()}}
    return StdioMcpSession(list(entry["command"]), env=env, cwd=str(ROOT))


class McpPluginManager:
    """Catalog + per-user statuses + lazy connector. Thread-safe."""

    def __init__(self, registry_path: Path | None = None, config_path: Path | None = None,
                 *, runner=None, connector=None):
        self.registry_path = Path(registry_path) if registry_path else REGISTRY_PATH
        self.config_path = Path(config_path) if config_path else user_config_path()
        self._registry = load_registry(self.registry_path)
        self._entries = {e["id"]: e for e in self._registry}
        self._runner = runner or _default_runner
        self._connector = connector or _default_connector
        self._lock = threading.RLock()
        self._config = self._load_config()
        self._config_mtime = self._mtime(self.config_path)
        self._registry_mtime = self._mtime(self.registry_path)
        self._sessions: dict[str, object] = {}
        self._tools_cache: dict[str, list[dict]] = {}
        self._decls: dict[str, list[dict]] = {}
        self._routes: dict[str, tuple[str, str]] = {}

    # ------------------------------------------------------------- config
    @staticmethod
    def _mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    def _reload_if_changed(self) -> None:
        """Pick up config/registry edits made by another process (the HUD toggles
        plugins through the CLI while a voice session keeps this manager alive)."""
        with self._lock:
            cm = self._mtime(self.config_path)
            if cm != self._config_mtime:
                self._config = self._load_config()
                self._config_mtime = cm
            rm = self._mtime(self.registry_path)
            if rm != self._registry_mtime:
                try:
                    self._registry = load_registry(self.registry_path)
                    self._entries = {e["id"]: e for e in self._registry}
                except Exception:
                    pass
                self._registry_mtime = rm

    def _load_config(self) -> dict:
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("plugins"), dict):
                return {"version": 1, "plugins": data["plugins"]}
        except Exception:
            pass
        return {"version": 1, "plugins": {}}

    def _save_config(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._config, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.config_path)
        self._config_mtime = self._mtime(self.config_path)

    def _entry_state(self, plugin_id: str) -> dict:
        return dict(self._config["plugins"].get(plugin_id) or {})

    def _set_status(self, plugin_id: str, status: str, error: str = "") -> None:
        with self._lock:
            state = self._entry_state(plugin_id)
            state["status"] = status
            state["last_error"] = error[:500]
            state["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._config["plugins"][plugin_id] = state
            self._save_config()

    def _record_error(self, plugin_id: str, error: str) -> None:
        """Persist a runtime error without rewriting the config when unchanged."""
        error = error[:500]
        if str(self._entry_state(plugin_id).get("last_error") or "") == error:
            return
        self._set_status(plugin_id, self.status_of(plugin_id), error=error)

    # ------------------------------------------------------------- status
    def status_of(self, plugin_id: str) -> str:
        self._reload_if_changed()
        status = str(self._entry_state(plugin_id).get("status") or NOT_INSTALLED)
        return status if status in STATUSES else NOT_INSTALLED

    def entry(self, plugin_id: str) -> dict | None:
        entry = self._entries.get(plugin_id)
        return dict(entry) if entry else None

    def is_dangerous(self, plugin_id: str) -> bool:
        entry = self._entries.get(plugin_id)
        return bool(entry and entry.get("dangerous"))

    def statuses(self) -> list[dict]:
        self._reload_if_changed()
        out = []
        for entry in self._registry:
            state = self._entry_state(entry["id"])
            out.append({
                "id": entry["id"],
                "label": entry.get("label") or entry["id"],
                "description": entry.get("description") or "",
                "category": entry.get("category") or "",
                "dangerous": bool(entry.get("dangerous")),
                "status": self.status_of(entry["id"]),
                "last_error": str(state.get("last_error") or ""),
            })
        return out

    # ------------------------------------------------------------- actions
    def _unknown(self, plugin_id: str) -> dict:
        return {"ok": False, "status": "unknown_plugin", "plugin_id": plugin_id,
                "message": f"No MCP plugin {plugin_id!r} in the catalog. "
                           f"Known: {', '.join(sorted(self._entries))}."}

    def _needs_confirmation(self, plugin_id: str, action: str) -> dict:
        return {"ok": False, "status": "needs_confirmation", "plugin_id": plugin_id,
                "message": f"Plugin {plugin_id!r} is powerful ({action} needs the user's own "
                           "approval). Ask the user to approve it, or have them toggle it in "
                           "/settings. Do not retry around the refusal."}

    def install(self, plugin_id: str, *, confirmed: bool = False) -> dict:
        entry = self._entries.get(plugin_id)
        if entry is None:
            return self._unknown(plugin_id)
        if self.status_of(plugin_id) == INSTALLING:
            return {"ok": True, "status": INSTALLING, "plugin_id": plugin_id,
                    "message": f"Plugin {entry.get('label', plugin_id)!r} is already downloading."}
        if self.status_of(plugin_id) in (INSTALLED_DISABLED, ACTIVE):
            return {"ok": True, "status": self.status_of(plugin_id), "plugin_id": plugin_id,
                    "message": f"Plugin {entry.get('label', plugin_id)!r} is already installed."}
        if entry.get("dangerous") and not confirmed:
            return self._needs_confirmation(plugin_id, "installing")
        self._set_status(plugin_id, INSTALLING)
        cmd = [str(c) for c in (entry.get("install_command") or entry.get("command") or [])]
        env = {**os.environ, **{str(k): str(v) for k, v in (entry.get("env") or {}).items()}}
        timeout = float(entry.get("install_timeout_s") or INSTALL_TIMEOUT_S)
        try:
            rc, tail = self._runner(cmd, timeout, env)
        except Exception as exc:  # a runner seam must never crash the agent loop
            rc, tail = 127, f"{type(exc).__name__}: {exc}"
        if rc == 0:
            self._set_status(plugin_id, INSTALLED_DISABLED)
            return {"ok": True, "status": INSTALLED_DISABLED, "plugin_id": plugin_id,
                    "message": f"Plugin {entry.get('label', plugin_id)!r} installed. "
                               "Enable it to let Nyx use it."}
        self._set_status(plugin_id, NOT_INSTALLED, error=tail)
        return {"ok": False, "status": "install_failed", "plugin_id": plugin_id,
                "message": f"Installing {entry.get('label', plugin_id)!r} failed "
                           f"(exit {rc}): {tail[-300:]}"}

    def enable(self, plugin_id: str, *, confirmed: bool = False) -> dict:
        entry = self._entries.get(plugin_id)
        if entry is None:
            return self._unknown(plugin_id)
        if entry.get("dangerous") and not confirmed:
            return self._needs_confirmation(plugin_id, "enabling")
        if self.status_of(plugin_id) == NOT_INSTALLED:
            got = self.install(plugin_id, confirmed=confirmed)
            if not got.get("ok"):
                return got
        self._set_status(plugin_id, ACTIVE)
        return {"ok": True, "status": ACTIVE, "plugin_id": plugin_id,
                "message": f"Plugin {entry.get('label', plugin_id)!r} is now active. Its tools "
                           "appear as mcp_<plugin>_<tool> from the next session; in this "
                           "session call them with manage_mcp_plugin action='call'."}

    def disable(self, plugin_id: str) -> dict:
        entry = self._entries.get(plugin_id)
        if entry is None:
            return self._unknown(plugin_id)
        self._close_session(plugin_id)
        status = self.status_of(plugin_id)
        if status == ACTIVE:
            self._set_status(plugin_id, INSTALLED_DISABLED)
            status = INSTALLED_DISABLED
        return {"ok": True, "status": status, "plugin_id": plugin_id,
                "message": f"Plugin {entry.get('label', plugin_id)!r} is off; Nyx will not start it."}

    def manage(self, plugin_id: str, action: str, *, tool: str = "",
               arguments=None, confirmed: bool = False) -> dict:
        action = str(action or "").strip().lower()
        if action == "install":
            return self.install(plugin_id, confirmed=confirmed)
        if action == "enable":
            return self.enable(plugin_id, confirmed=confirmed)
        if action == "disable":
            return self.disable(plugin_id)
        if action == "status":
            entry = self._entries.get(plugin_id)
            if entry is None:
                return self._unknown(plugin_id)
            state = self._entry_state(plugin_id)
            return {"ok": True, "status": self.status_of(plugin_id), "plugin_id": plugin_id,
                    "dangerous": bool(entry.get("dangerous")),
                    "last_error": str(state.get("last_error") or ""),
                    "message": f"{entry.get('label', plugin_id)!r} is {self.status_of(plugin_id)}."}
        if action == "call":
            return self.call(plugin_id, tool, arguments, confirmed=confirmed)
        return {"ok": False, "status": "unknown_action", "plugin_id": plugin_id,
                "message": f"Unknown action {action!r}; use install, enable, disable, call or status."}

    # ------------------------------------------------------------- lazy sessions
    def _close_session(self, plugin_id: str) -> None:
        with self._lock:
            session = self._sessions.pop(plugin_id, None)
            self._tools_cache.pop(plugin_id, None)
            self._decls.pop(plugin_id, None)
            for name in [n for n, (pid, _t) in self._routes.items() if pid == plugin_id]:
                self._routes.pop(name, None)
        if session is not None:
            try:
                session.close()
            except Exception:
                pass

    def _session(self, plugin_id: str):
        with self._lock:
            session = self._sessions.get(plugin_id)
            if session is None:
                session = self._connector(self._entries[plugin_id])
                self._sessions[plugin_id] = session
            return session

    def _session_tools(self, plugin_id: str) -> list[dict]:
        """tools/list, cached per live session (invalidated on close/error)."""
        with self._lock:
            cached = self._tools_cache.get(plugin_id)
        if cached is not None:
            return cached
        tools = self._session(plugin_id).list_tools()
        with self._lock:
            self._tools_cache[plugin_id] = tools
        return tools

    def active_declarations(self) -> tuple[list[dict], dict[str, tuple[str, str]]]:
        """Declarations + routes for ACTIVE plugins only; others are never started."""
        self._reload_if_changed()
        decls: list[dict] = []
        routes: dict[str, tuple[str, str]] = {}
        for entry in self._registry:
            plugin_id = entry["id"]
            if self.status_of(plugin_id) != ACTIVE:
                continue
            try:
                tools = self._session_tools(plugin_id)
            except Exception as exc:  # a broken server must not block the session
                self._record_error(plugin_id, f"{type(exc).__name__}: {exc}")
                self._close_session(plugin_id)
                continue
            mine = []
            for tool in tools:
                name = decl_name(plugin_id, str(tool.get("name") or "tool"))
                schema = _gemini_schema(tool.get("inputSchema") or tool.get("parameters")
                                        or {"type": "object", "properties": {}})
                if not isinstance(schema, dict) or schema.get("type") != "OBJECT":
                    schema = {"type": "OBJECT", "properties": schema.get("properties") or {}}
                mine.append({"name": name,
                             "description": f"[{entry.get('label', plugin_id)}] "
                                            f"{tool.get('description') or tool.get('name') or ''}"[:500],
                             "parameters": schema})
                routes[name] = (plugin_id, str(tool.get("name")))
            with self._lock:
                self._decls[plugin_id] = mine
                self._routes.update(routes)
            decls.extend(mine)
        return decls, routes

    def routes(self) -> dict[str, tuple[str, str]]:
        """Declared-name routing from the last active_declarations() build."""
        with self._lock:
            return dict(self._routes)

    def call(self, plugin_id: str, tool: str, arguments=None, *, confirmed: bool = False) -> dict:
        entry = self._entries.get(plugin_id)
        if entry is None:
            return self._unknown(plugin_id)
        if self.status_of(plugin_id) != ACTIVE:
            return {"ok": False, "status": "plugin_inactive", "plugin_id": plugin_id,
                    "message": f"Plugin {plugin_id!r} is {self.status_of(plugin_id)}; "
                               "enable it before calling its tools."}
        if entry.get("dangerous") and not confirmed:
            return self._needs_confirmation(plugin_id, f"calling {tool or 'a tool'} on")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments) if arguments.strip() else {}
            except ValueError as exc:
                return {"ok": False, "status": "bad_arguments", "plugin_id": plugin_id,
                        "message": f"arguments is not valid JSON: {exc}"}
        if not isinstance(arguments, dict):
            arguments = {"value": arguments}
        try:
            text = self._session(plugin_id).call_tool(str(tool or ""), arguments)
        except Exception as exc:
            self._record_error(plugin_id, f"{type(exc).__name__}: {exc}")
            self._close_session(plugin_id)
            return {"ok": False, "status": "call_failed", "plugin_id": plugin_id,
                    "message": f"Plugin tool {tool!r} failed: {type(exc).__name__}: {exc}"}
        return {"ok": True, "status": "ok", "plugin_id": plugin_id, "tool": str(tool or ""),
                "result": text}

    def call_by_decl_name(self, name: str, arguments=None, *, confirmed: bool = False) -> dict:
        route = self._routes.get(name)
        if route is None:
            self.active_declarations()
            route = self._routes.get(name)
        if route is None:
            return {"ok": False, "status": "unknown_tool", "tool": name,
                    "message": f"No active MCP plugin provides {name!r}."}
        plugin_id, tool = route
        return self.call(plugin_id, tool, arguments, confirmed=confirmed)

    def close_all(self) -> None:
        for plugin_id in list(self._sessions):
            self._close_session(plugin_id)


_MANAGER: McpPluginManager | None = None
_MANAGER_LOCK = threading.Lock()


def get_manager() -> McpPluginManager:
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = McpPluginManager()
        return _MANAGER


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Nyx lazy MCP plugin manager")
    ap.add_argument("action", nargs="?", choices=["install", "enable", "disable", "list"],
                    help="default: list")
    ap.add_argument("plugin_id", nargs="?", default="")
    ap.add_argument("--status-json", action="store_true", help="print statuses as JSON (HUD /settings)")
    ap.add_argument("--yes", action="store_true",
                    help="operator already confirmed (physical click in the bar / explicit CLI use)")
    ap.add_argument("--config", default="", help="user config path override (tests)")
    ap.add_argument("--registry", default="", help="registry path override (tests)")
    args = ap.parse_args(argv)
    manager = McpPluginManager(
        registry_path=Path(args.registry) if args.registry else None,
        config_path=Path(args.config) if args.config else user_config_path())
    if args.status_json:
        print(json.dumps(manager.statuses(), ensure_ascii=False))
        return 0
    action = args.action or "list"
    if action == "list":
        for row in manager.statuses():
            mark = "!" if row["dangerous"] else " "
            print(f"[{mark}] {row['id']:<18} {row['status']:<18} {row['label']}")
        return 0
    if not args.plugin_id:
        print(f"{action} needs a plugin id", file=sys.stderr)
        return 2
    result = manager.manage(args.plugin_id, action, confirmed=args.yes)
    print(json.dumps(result, ensure_ascii=False))
    if result.get("status") == "needs_confirmation":
        return 3
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
