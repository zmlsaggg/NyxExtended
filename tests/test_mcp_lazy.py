"""Lazy MCP plugin manager: catalog, statuses, safety gate, declarations, routing."""
from __future__ import annotations

import json
import pathlib as _pl
import sys as _sys
import tempfile
import unittest
from pathlib import Path

_sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[1] / "nyx"))

import mcp_lazy


class FakeSession:
    def __init__(self, tools):
        self._tools = tools
        self.calls = []
        self.closed = False

    def list_tools(self):
        return list(self._tools)

    def call_tool(self, name, arguments=None):
        self.calls.append((name, arguments or {}))
        return f"ran {name} with {arguments}"

    def close(self):
        self.closed = True


def make_manager(tmp, *, rc=0, tools_by_plugin=None):
    registry = Path(tmp) / "registry.json"
    registry.write_text(json.dumps({"plugins": [
        {"id": "ffmpeg", "label": "FFmpeg", "command": ["ffmpeg-mcp"],
         "install_command": ["install-ffmpeg"]},
        {"id": "desktop-commander", "label": "Desktop Commander", "dangerous": True,
         "command": ["dc-mcp"], "install_command": ["install-dc"]},
    ]}), encoding="utf-8")
    config = Path(tmp) / "mcp_config.json"
    ran = []

    def runner(cmd, timeout, env=None):
        ran.append(list(cmd))
        return rc, "install ok" if rc == 0 else "boom"

    sessions = {}

    def connector(entry):
        tools = (tools_by_plugin or {}).get(entry["id"], [
            {"name": "probe", "description": "Probe the thing",
             "inputSchema": {"type": "object",
                             "properties": {"path": {"type": "string"}},
                             "required": ["path"]}}])
        session = FakeSession(tools)
        sessions[entry["id"]] = session
        return session

    manager = mcp_lazy.McpPluginManager(registry, config, runner=runner, connector=connector)
    return manager, config, ran, sessions


class RegistryTests(unittest.TestCase):
    def test_shipped_catalog_has_the_expected_plugins(self):
        entries = {e["id"]: e for e in mcp_lazy.load_registry()}
        for pid in ("blender", "meshy", "rodin", "comfyui", "ffmpeg",
                    "desktop-commander", "playwright", "youtube-transcript",
                    "server-memory", "context7", "github"):
            self.assertIn(pid, entries, pid)
            self.assertTrue(entries[pid]["command"])
            self.assertTrue(entries[pid]["install_command"])
        self.assertTrue(entries["desktop-commander"]["dangerous"])
        self.assertFalse(entries["blender"]["dangerous"])

    def test_user_config_path_honours_env_then_localappdata(self):
        import os
        saved = {k: os.environ.get(k) for k in ("NYX_MCP_CONFIG", "LOCALAPPDATA")}
        try:
            os.environ["NYX_MCP_CONFIG"] = r"C:\tmp\cfg.json"
            self.assertEqual(mcp_lazy.user_config_path(), Path(r"C:\tmp\cfg.json"))
            del os.environ["NYX_MCP_CONFIG"]
            os.environ["LOCALAPPDATA"] = r"C:\Users\u\AppData\Local"
            self.assertTrue(str(mcp_lazy.user_config_path()).endswith(
                str(Path("Nyx") / "mcp_config.json")))
            del os.environ["LOCALAPPDATA"]
            self.assertTrue(str(mcp_lazy.user_config_path(Path("/repo"))).endswith(
                str(Path("results") / "mcp_config.json")))
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


class LifecycleTests(unittest.TestCase):
    def test_default_status_is_not_installed_and_nothing_connects(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager, _c, ran, sessions = make_manager(tmp)
            self.assertEqual(manager.status_of("ffmpeg"), "not_installed")
            decls, routes = manager.active_declarations()
            self.assertEqual(decls, [])
            self.assertEqual(routes, {})
            self.assertEqual(sessions, {})   # lazy: no server started for inactive plugins
            self.assertEqual(ran, [])

    def test_install_then_enable_persists_statuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager, config, ran, _s = make_manager(tmp)
            got = manager.install("ffmpeg")
            self.assertTrue(got["ok"], got)
            self.assertEqual(manager.status_of("ffmpeg"), "installed_disabled")
            self.assertEqual(ran, [["install-ffmpeg"]])
            got = manager.enable("ffmpeg")
            self.assertTrue(got["ok"], got)
            self.assertEqual(manager.status_of("ffmpeg"), "active")
            saved = json.loads(Path(config).read_text(encoding="utf-8"))
            self.assertEqual(saved["plugins"]["ffmpeg"]["status"], "active")

    def test_enable_auto_installs_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager, _c, ran, _s = make_manager(tmp)
            got = manager.enable("ffmpeg")
            self.assertTrue(got["ok"], got)
            self.assertEqual(manager.status_of("ffmpeg"), "active")
            self.assertEqual(ran, [["install-ffmpeg"]])

    def test_failed_install_stays_not_installed_with_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager, _c, _r, _s = make_manager(tmp, rc=3)
            got = manager.install("ffmpeg")
            self.assertFalse(got["ok"])
            self.assertEqual(got["status"], "install_failed")
            self.assertEqual(manager.status_of("ffmpeg"), "not_installed")
            self.assertIn("boom", manager.statuses()[0]["last_error"])

    def test_disable_turns_off_and_closes_the_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager, _c, _r, sessions = make_manager(tmp)
            manager.enable("ffmpeg")
            manager.active_declarations()
            session = sessions["ffmpeg"]
            got = manager.disable("ffmpeg")
            self.assertTrue(got["ok"])
            self.assertEqual(manager.status_of("ffmpeg"), "installed_disabled")
            self.assertTrue(session.closed)

    def test_unknown_plugin_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager, _c, _r, _s = make_manager(tmp)
            got = manager.manage("nope", "enable")
            self.assertFalse(got["ok"])
            self.assertEqual(got["status"], "unknown_plugin")


class SafetyTests(unittest.TestCase):
    def test_dangerous_plugin_needs_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager, _c, ran, _s = make_manager(tmp)
            got = manager.enable("desktop-commander")
            self.assertFalse(got["ok"])
            self.assertEqual(got["status"], "needs_confirmation")
            self.assertEqual(manager.status_of("desktop-commander"), "not_installed")
            self.assertEqual(ran, [])
            got = manager.enable("desktop-commander", confirmed=True)
            self.assertTrue(got["ok"], got)
            self.assertEqual(manager.status_of("desktop-commander"), "active")

    def test_dangerous_tool_call_needs_confirmation_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager, _c, _r, _s = make_manager(tmp)
            manager.enable("desktop-commander", confirmed=True)
            got = manager.call("desktop-commander", "run", {"cmd": "ls"})
            self.assertEqual(got["status"], "needs_confirmation")
            got = manager.call("desktop-commander", "run", '{"cmd": "ls"}', confirmed=True)
            self.assertTrue(got["ok"], got)
            self.assertIn("ls", got["result"])


class DeclarationsTests(unittest.TestCase):
    def test_only_active_plugins_declare_tools_with_prefixed_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager, _c, _r, sessions = make_manager(tmp)
            manager.enable("ffmpeg")
            decls, routes = manager.active_declarations()
            self.assertEqual([d["name"] for d in decls], ["mcp_ffmpeg_probe"])
            self.assertEqual(routes["mcp_ffmpeg_probe"], ("ffmpeg", "probe"))
            # Gemini schema: uppercase types, object with properties.
            params = decls[0]["parameters"]
            self.assertEqual(params["type"], "OBJECT")
            self.assertEqual(params["properties"]["path"]["type"], "STRING")
            self.assertNotIn("desktop-commander", sessions)  # never started

    def test_declared_tool_call_routes_and_call_through_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager, _c, _r, sessions = make_manager(tmp)
            manager.enable("ffmpeg")
            manager.active_declarations()
            got = manager.call_by_decl_name("mcp_ffmpeg_probe", {"path": "a.mp4"})
            self.assertTrue(got["ok"], got)
            self.assertEqual(sessions["ffmpeg"].calls, [("probe", {"path": "a.mp4"})])
            got = manager.manage("ffmpeg", "call", tool="probe",
                                 arguments='{"path": "b.mp4"}')
            self.assertTrue(got["ok"], got)
            self.assertEqual(sessions["ffmpeg"].calls[-1], ("probe", {"path": "b.mp4"}))

    def test_call_on_inactive_plugin_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager, _c, _r, _s = make_manager(tmp)
            got = manager.call("ffmpeg", "probe", {})
            self.assertFalse(got["ok"])
            self.assertEqual(got["status"], "plugin_inactive")

    def test_manage_tool_declaration_shape(self):
        self.assertEqual(mcp_lazy.MANAGE_TOOL["name"], "manage_mcp_plugin")
        props = mcp_lazy.MANAGE_TOOL["parameters"]["properties"]
        self.assertEqual(set(props), {"plugin_id", "action", "tool", "arguments"})


class CliTests(unittest.TestCase):
    def test_status_json_and_needs_confirmation_exit_code(self):
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / "registry.json"
            registry.write_text(json.dumps({"plugins": [
                {"id": "desktop-commander", "label": "Desktop Commander",
                 "dangerous": True, "command": ["dc-mcp"]}]}), encoding="utf-8")
            config = Path(tmp) / "cfg.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = mcp_lazy.main(["--status-json", "--config", str(config),
                                    "--registry", str(registry)])
            self.assertEqual(rc, 0)
            rows = json.loads(buf.getvalue())
            self.assertEqual(rows[0]["status"], "not_installed")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = mcp_lazy.main(["enable", "desktop-commander", "--config", str(config),
                                    "--registry", str(registry)])
            self.assertEqual(rc, 3)  # needs_confirmation: fail closed without --yes


class OptimizationTests(unittest.TestCase):
    def test_external_config_edit_is_picked_up_without_restart(self):
        # The HUD toggles plugins via a separate CLI process; a long-lived manager
        # (voice session) must see that without being recreated.
        with tempfile.TemporaryDirectory() as tmp:
            manager, config, _r, _s = make_manager(tmp)
            self.assertEqual(manager.status_of("ffmpeg"), "not_installed")
            Path(config).parent.mkdir(parents=True, exist_ok=True)
            Path(config).write_text(json.dumps(
                {"version": 1, "plugins": {"ffmpeg": {"status": "active"}}}), encoding="utf-8")
            self.assertEqual(manager.status_of("ffmpeg"), "active")

    def test_tools_list_is_cached_per_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager, _c, _r, sessions = make_manager(tmp)
            manager.enable("ffmpeg")
            manager.active_declarations()
            session = sessions["ffmpeg"]
            calls = []
            orig = session.list_tools
            session.list_tools = lambda: (calls.append(1), orig())[1]
            # Same live session: a second declarations build must not re-ask the server.
            manager.active_declarations()
            self.assertEqual(calls, [])  # cached tools, no new tools/list roundtrip


if __name__ == "__main__":
    unittest.main()
