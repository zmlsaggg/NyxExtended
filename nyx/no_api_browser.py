"""Experimental no-API brain: uses a public playground through its visible browser UI.

No private website endpoints, cookies, tokens, or hidden APIs are accessed. The playground
must be usable in the user's normal browser session and may require sign-in/CAPTCHA.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
SETTINGS = ROOT / "results" / "settings.json"
BROWSER_NAME = "Browser playground"

SITES = {
    "DeepSeek": "https://chat.deepseek.com/",
    "Qwen": "https://chat.qwen.ai/",
    "Google AI Mode": "https://www.google.com/search?udm=50",
}


def read_settings() -> dict[str, Any]:
    try:
        value = json.loads(SETTINGS.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def any_api_key_configured() -> bool:
    """Check all API credential sources supported by Nyx, without returning key material."""
    try:
        from api_brain import find_api_key
        names = (
            "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "FIREWORKS_API_KEY",
            "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "XAI_API_KEY",
        )
        return any(bool(find_api_key(name)) for name in names)
    except Exception:
        return any(bool(__import__("os").environ.get(name, "").strip()) for name in (
            "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "FIREWORKS_API_KEY",
            "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "XAI_API_KEY",
        ))


def resolve_mode(mode: str | None, has_key: bool) -> bool:
    """True means use browser; auto follows key availability, On/Off are manual overrides."""
    value = (mode or "auto").strip().lower()
    if value in ("on", "true", "1"):
        return True
    if value in ("off", "false", "0"):
        return False
    return not has_key


def no_api_enabled(settings: dict[str, Any] | None = None) -> bool:
    data = settings if isinstance(settings, dict) else read_settings()
    return resolve_mode(str(data.get("no_api_mode") or "auto"), any_api_key_configured())


def selected_site(settings: dict[str, Any] | None = None) -> str:
    data = settings if isinstance(settings, dict) else read_settings()
    value = str(data.get("no_api_site") or "DeepSeek")
    return value if value in SITES else "DeepSeek"


_SENSITIVE_LINE = re.compile(
    r"(?i)(password|passcode|one.?time.?code|verification.?code|otp|api.?key|bearer|"
    r"access.?token|refresh.?token|secret|credit.?card|card.?number|cvv|cvc|"
    r"парол|код.?подтвержден|ключ.?api|токен|секрет|номер.?карты|пин.?код)"
)
_EMAIL = re.compile(r"(?i)\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b")
_LONG_NUMBER = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")


def _sanitize_screen(text: str) -> str:
    """Avoid sending obvious credential/contact/payment fields to a public playground."""
    safe: list[str] = []
    for line in (text or "").splitlines():
        if _SENSITIVE_LINE.search(line):
            continue
        line = _EMAIL.sub("[email hidden]", line)
        line = _LONG_NUMBER.sub("[number hidden]", line)
        safe.append(line)
    return "\n".join(safe)[:6500]


def _browser_windows() -> list[int]:
    """Visible Chromium/Firefox top-level windows, newest/topmost first."""
    try:
        import win32gui
        found: list[int] = []

        def visit(hwnd: int, _: Any) -> None:
            if not win32gui.IsWindowVisible(hwnd):
                return
            cls = win32gui.GetClassName(hwnd)
            title = win32gui.GetWindowText(hwnd)
            if cls in ("Chrome_WidgetWin_1", "MozillaWindowClass") and title:
                found.append(hwnd)

        win32gui.EnumWindows(visit, None)
        return found
    except Exception:
        return []


def _browser_prompt(goal: str, window: str, screen: str, context: str, prior: str = "") -> str:
    context = _sanitize_screen(context)
    prior = _sanitize_screen(prior)
    return f"""You are Nyx, an experimental desktop assistant. The user asked you to control their Windows computer.
Return ONLY one valid JSON object, no Markdown and no text outside it:
{{"reply":"short Russian status or final answer","actions":[{{"op":"click","target_label":"exact visible control"}}],"done":false}}
Allowed actions (1–8 per turn):
- click/double/right: use exact target_label from visible_controls; x/y in 0..1000 only when no label exists
- type: text
- key: keys (examples: enter, tab, ctrl+l, ctrl+shift+esc)
- scroll: scroll_delta (negative is down)
- open_app: app (open/switch to an installed app through Nyx)
Rules:
- Use ONLY the current window's visible controls and screen text. Do not invent labels or report success without evidence.
- For ordinary desktop tasks, take the next small, verifiable steps. Re-check the screen after each act.
- Never send messages/emails, publish, submit forms, make purchases/payments, delete data, change passwords, or grant permissions. Stop and ask the user to confirm such actions.
- Do not read, repeat, or expose passwords, API keys, or other secrets.
- Use at most 8 actions per response. If no action is needed, return actions=[] and answer in reply.
- Set done=true only when the user's goal is visibly complete.
- The playground is a text-only model here: do not claim to have seen images or the desktop outside the supplied text.
Task: {goal}
Current window: {window}
Current visible controls and screen text:
{screen[:6500]}
Conversation/context:
{context[:1800]}
Previous action result:
{prior[:3500]}
"""


def _decode_json_object(text: str, *, require_done: bool = False) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    found: dict[str, Any] | None = None
    for i, char in enumerate(text):
        if char != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text[i:])
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("reply") == "short Russian status or final answer":
            continue
        if require_done and not isinstance(obj.get("done"), bool):
            continue
        if ("actions" in obj or "reply" in obj or "visible_controls" in obj or "screen_text_now" in obj):
            found = obj
    return found


def _observation(text: str) -> dict[str, Any]:
    # slip_observe returns one outer JSON object. Parse it as a whole first so braces
    # inside screen_text_now (including JSON shown on the page) cannot override it.
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        value = None
    if isinstance(value, dict) and ("visible_controls" in value or "screen_text_now" in value):
        return value

    decoder = json.JSONDecoder()
    for i, char in enumerate(text):
        if char != "{":
            continue
        try:
            candidate, _ = decoder.raw_decode(text[i:])
        except ValueError:
            continue
        if isinstance(candidate, dict) and ("visible_controls" in candidate or "screen_text_now" in candidate):
            return candidate
    return {}


def _screen_text(obs: dict[str, Any]) -> str:
    value = obs.get("screen_text_now", "")
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value or "")


def _controls(obs: dict[str, Any]) -> str:
    value = obs.get("visible_controls", "")
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _composer_label(controls: str) -> str | None:
    items = [x.strip() for x in re.split(r",\s*|\n|\s+\|\|\s+", controls) if x.strip()]
    candidates: list[tuple[int, str]] = []
    for item in items:
        prefix, _, name = item.partition(":")
        p, n = prefix.strip().lower(), name.strip()
        if p not in ("edit", "text", "textbox", "combobox", "combo", "cmb"):
            continue
        low = (item + " " + n).casefold()
        if any(bad in low for bad in ("password", "email", "address", "url", "username")):
            continue
        score = 0
        for word in ("message", "ask", "prompt", "chat", "anything", "search"):
            if word in low:
                score += 4
        if p in ("edit", "textbox", "text"):
            score += 1
        candidates.append((score, item))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    # A generic unnamed Edit is acceptable only when it is the sole candidate.
    if candidates[0][0] < 2:
        return None
    return candidates[0][1]


def _validated_actions(value: Any) -> tuple[list[dict[str, Any]], str | None]:
    if not isinstance(value, list):
        return [], None
    allowed = {"click", "double", "right", "type", "key", "scroll", "open_app"}
    result: list[dict[str, Any]] = []
    for raw in value[:8]:
        if not isinstance(raw, dict):
            continue
        op = str(raw.get("op") or "").lower()
        if op not in allowed:
            continue
        step: dict[str, Any] = {"op": op}
        if op == "open_app":
            app = str(raw.get("app") or raw.get("value") or "").strip()[:100]
            if app:
                step["app"] = app
                result.append(step)
            continue
        label = raw.get("target_label")
        if isinstance(label, str) and label.strip():
            step["target_label"] = label.strip()[:240]
        if op == "type":
            val = raw.get("text")
            if isinstance(val, str) and val:
                step["text"] = val[:3000]
            else:
                continue
        elif op == "key":
            val = raw.get("keys")
            if isinstance(val, str) and val.strip():
                step["keys"] = val.strip()[:60]
            else:
                continue
        elif op == "scroll":
            val = raw.get("scroll_delta", -3)
            try:
                step["scroll_delta"] = max(-20, min(20, int(val)))
            except (TypeError, ValueError):
                step["scroll_delta"] = -3
        else:
            for key in ("x", "y"):
                if key in raw:
                    try:
                        number = int(raw[key])
                    except (TypeError, ValueError):
                        continue
                    if 0 <= number <= 1000:
                        step[key] = number
        if op in ("click", "double", "right") and not step.get("target_label") and not (
            "x" in step and "y" in step
        ):
            continue
        result.append(step)
    return result, None


async def _call(slip: Any, name: str, args: dict[str, Any] | None = None) -> str:
    text, _ = await slip.call(name, args or {})
    if text.startswith("ERROR:"):
        raise RuntimeError(text[:500])
    return text


async def _observe(slip: Any) -> dict[str, Any]:
    return _observation(await _call(slip, "slip_observe"))


async def _find_browser_window(before: set[int], timeout_s: float = 18.0) -> int | None:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        windows = _browser_windows()
        newer = [hwnd for hwnd in windows if hwnd not in before]
        if newer:
            return newer[0]
        if windows:
            return windows[0]
        await asyncio.sleep(0.35)
    return None


async def _open_playground(site: str, status: Callable[[str, str], None]) -> tuple[int, str]:
    url = SITES[site]
    before = set(_browser_windows())
    status("working", f"Открываю {site} в браузере…")
    opened = webbrowser.open_new(url)
    if not opened:
        try:
            import os
            os.startfile(url)  # type: ignore[attr-defined]
        except Exception as exc:
            raise RuntimeError(f"Не удалось открыть браузер: {exc}") from exc
    hwnd = await _find_browser_window(before)
    if not hwnd:
        raise RuntimeError("Не удалось найти окно браузера. Проверь браузер по умолчанию и повтори запрос.")
    return hwnd, url


async def _wait_composer(slip: Any, site: str, status: Callable[[str, str], None],
                         timeout_s: float = 90.0) -> tuple[str, dict[str, Any]]:
    deadline = time.monotonic() + timeout_s
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = await _observe(slip)
        controls = _controls(last)
        label = _composer_label(controls)
        if label:
            return label, last
        low = (controls + " " + _screen_text(last)).casefold()
        if any(word in low for word in ("captcha", "verify you are human", "sign in", "log in", "войти", "авториза")):
            status("working", f"{site}: войди в аккаунт или пройди проверку в открытом окне…")
        else:
            status("working", f"Ожидаю загрузку {site}…")
        await asyncio.sleep(2.0)
    raise RuntimeError(f"{site} не показал поле чата. Возможно, нужен вход/CAPTCHA или сайт изменил интерфейс. "
                       f"Открой сайт вручную и проверь, что чат доступен.")


async def _send_to_playground(slip: Any, composer: str, message: str) -> str:
    # Enter submits in the supported chat composers. The MCP safety/confirmation layer
    # remains active; this is ordinary keyboard input into the visible page.
    return await _call(slip, "slip_act", {"steps": [
        {"op": "click", "target_label": composer},
        {"op": "type", "text": message},
        {"op": "key", "keys": "enter"},
    ]})


async def _wait_answer(slip: Any, before: str, timeout_s: float,
                       status: Callable[[str, str], None], site: str) -> tuple[dict[str, Any] | None, str]:
    deadline = time.monotonic() + timeout_s
    started = time.monotonic()
    last_screen = ""
    stable = 0
    old_parsed = _decode_json_object(before, require_done=True)
    old_signature = json.dumps(old_parsed, ensure_ascii=False, sort_keys=True) if old_parsed else ""
    while time.monotonic() < deadline:
        obs = await _observe(slip)
        screen = _screen_text(obs)
        parsed = _decode_json_object(screen, require_done=True)
        if parsed and ("reply" in parsed or "actions" in parsed):
            signature = json.dumps(parsed, ensure_ascii=False, sort_keys=True)
            if signature == old_signature:
                await asyncio.sleep(2.0)
                continue
            stable = stable + 1 if signature == last_screen else 0
            last_screen = signature
            if stable >= 1:
                return parsed, screen
        elif screen and screen != before and len(screen.strip()) > 60:
            # Keep a plain-text fallback for playgrounds that do not honor the JSON contract.
            signature = screen[-2200:]
            stable = stable + 1 if signature == last_screen else 0
            last_screen = signature
            if stable >= 3 and time.monotonic() - started >= 15.0:
                return None, screen
        status("working", f"{site} генерирует ответ…")
        await asyncio.sleep(2.0)
    raise RuntimeError(f"{site} не вернул ответ за отведённое время. Проверь чат в браузере.")


async def _run_async(goal: str, window: int, *, confirm: str, status: Callable[[str, str], None],
                     timeout_s: float, context: str, sandbox: str) -> dict[str, Any]:
    from api_brain import Slip

    site = selected_site()
    slip = Slip(confirm)
    t0 = time.perf_counter()
    target_window = int(window)
    browser_window: int | None = None
    same_window = False
    steps_done: list[str] = []
    answer = ""
    max_turns = 14
    try:
        await slip.open()
        await _call(slip, "slip_attach", {"window": str(target_window), "goal": goal, "sandbox": sandbox})
        target_obs = await _observe(slip)
        target_screen = _sanitize_screen(
            (_controls(target_obs) + "\n" + _screen_text(target_obs)).strip()
        ) or "No readable screen text."
        import win32gui
        initial_target_title = win32gui.GetWindowText(target_window) if win32gui.IsWindow(target_window) else "desktop"

        browser_window, _ = await _open_playground(site, status)
        same_window = browser_window == target_window
        if same_window:
            raise RuntimeError(
                "Браузер открыл playground в том же окне, которым Nyx управляет. "
                "Разреши открытие отдельного окна браузера и повтори запрос, чтобы не потерять исходную вкладку."
            )
        await _call(slip, "slip_attach", {"window": str(browser_window), "goal": goal})
        composer, _ = await _wait_composer(slip, site, status, timeout_s=min(90.0, timeout_s))
        prior_result = ""
        for turn in range(max_turns):
            message = _browser_prompt(goal, initial_target_title, target_screen, context, prior_result)
            status("working", f"{site} · запрос {turn + 1}/{max_turns}")
            before_obs = await _observe(slip)
            before_text = _screen_text(before_obs)
            send_result = await _send_to_playground(slip, composer, message)
            if "refused" in send_result.casefold() or "blocked" in send_result.casefold():
                raise RuntimeError("Отправка запроса в браузере остановлена настройкой подтверждений Nyx. "
                                   "Разреши это действие в настройках разрешений и повтори.")
            parsed, screen_after = await _wait_answer(
                slip, before_text, timeout_s=min(150.0, timeout_s), status=status, site=site
            )
            if parsed is None:
                answer = screen_after[-2400:].strip() or "Ответ получен, но сайт не вернул ожидаемый JSON."
                break
            reply = str(parsed.get("reply") or "").strip()
            actions, _ = _validated_actions(parsed.get("actions"))
            done = bool(parsed.get("done"))
            if not actions:
                answer = reply or "Готово."
                if not answer and not done:
                    answer = "Playground не предложил дальнейших действий."
                break

            # Return to the user's target window before executing any local action.
            await _call(slip, "slip_attach", {"window": str(target_window), "goal": goal, "sandbox": sandbox})
            target_obs = await _observe(slip)
            target_screen = _sanitize_screen((_controls(target_obs) + "\n" + _screen_text(target_obs)).strip())
            action_summaries: list[str] = []
            remaining = list(actions)
            while remaining:
                batch = remaining.pop(0)
                if batch["op"] == "open_app":
                    result = await _call(slip, "slip_open", {"app": batch["app"]})
                    match = re.search(r'"window"\s*:\s*(\d+)', result)
                    if match:
                        target_window = int(match.group(1))
                    action_count = 1
                    action_summaries.append(f"Открыто приложение: {batch['app']}. {result[:500]}")
                else:
                    run_steps = [batch]
                    while remaining and len(run_steps) < 8 and remaining[0]["op"] != "open_app":
                        run_steps.append(remaining.pop(0))
                    result = await _call(slip, "slip_act", {"steps": run_steps})
                    action_count = len(run_steps)
                    action_summaries.append(result[:2500])
                status("working", f"Выполняю шаги · {len(steps_done) + 1}")
                steps_done.append(f"Turn {turn + 1}: {action_count} action(s)")
            target_obs = await _observe(slip)
            target_screen = _sanitize_screen((_controls(target_obs) + "\n" + _screen_text(target_obs)).strip())
            prior_result = "\n".join(action_summaries)[-3500:]
            if done:
                answer = reply or "Задача выполнена."
                break
            # Reattach the playground to send the next observation. The website session stays open.
            await _call(slip, "slip_attach", {"window": str(browser_window), "goal": goal})
            composer, _ = await _wait_composer(slip, site, status, timeout_s=30.0)
        else:
            answer = "Достигнут лимит экспериментального браузерного режима; часть задачи может остаться."
        # Attach the target before the final check, so slip_done verifies the actual app, not the playground.
        await _call(slip, "slip_attach", {"window": str(target_window), "goal": goal, "sandbox": sandbox})
        try:
            done_result = await _call(slip, "slip_done", {"answer": answer})
            if "not_done_yet" in done_result:
                answer = (answer + "\nПроверка Nyx: " + done_result[:500]).strip()
                status_value = "unverified"
            else:
                status_value = "done"
        except Exception:
            status_value = "unverified"
        return {"status": status_value, "answer": answer[:1800], "brain": BROWSER_NAME,
                "calls": len(steps_done), "total_tokens": 0,
                "seconds": round(time.perf_counter() - t0, 1), "steps": steps_done}
    except Exception as exc:
        try:
            await _call(slip, "slip_attach", {"window": str(target_window), "goal": goal, "sandbox": sandbox})
            await _call(slip, "slip_done", {"answer": ""})
        except Exception:
            pass
        return {"status": "error", "answer": f"Browser playground: {str(exc)[:700]}",
                "brain": BROWSER_NAME, "calls": len(steps_done), "total_tokens": 0,
                "seconds": round(time.perf_counter() - t0, 1), "steps": steps_done}
    finally:
        await slip.close()


def run(goal: str, window: int, *, confirm: str = "block",
        status: Callable[[str, str], None] | None = None, timeout_s: float = 300,
        context: str = "", sandbox: str = "") -> dict[str, Any]:
    say = status or (lambda state, caption: None)
    return asyncio.run(_run_async(goal, window, confirm=confirm, status=say,
                                  timeout_s=timeout_s, context=context, sandbox=sandbox))
