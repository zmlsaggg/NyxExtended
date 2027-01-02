#![windows_subsystem = "windows"]

mod gfx;

use gfx::{Color, Gfx, HudParams, Rect};
use std::io::{BufRead, BufReader, Write};
use std::os::windows::process::CommandExt;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use windows::core::{w, PCWSTR};
use windows::Win32::Foundation::*;
use windows::Win32::Graphics::Dwm::{DwmExtendFrameIntoClientArea, DwmGetWindowAttribute, DwmSetWindowAttribute, DWMWA_BORDER_COLOR, DWMWA_CLOAKED, DWMWA_COLOR_NONE};
use windows::Win32::UI::Controls::MARGINS;
use windows::Win32::Graphics::Gdi::{
    GetMonitorInfoW, MonitorFromPoint, MonitorFromWindow, MONITORINFO, MONITOR_DEFAULTTONEAREST,
    MONITOR_DEFAULTTOPRIMARY,
};
use windows::Win32::System::DataExchange::{
    CloseClipboard, EmptyClipboard, GetClipboardData, OpenClipboard, SetClipboardData,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Memory::{GlobalAlloc, GlobalLock, GlobalUnlock, GMEM_MOVEABLE};
use windows::Win32::System::SystemInformation::GetLocalTime;
use windows::Win32::UI::HiDpi::{
    GetDpiForWindow, SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
};
use windows::Win32::UI::Input::KeyboardAndMouse::{
    RegisterHotKey, SetFocus, SetCapture, ReleaseCapture, HOT_KEY_MODIFIERS, MOD_CONTROL, MOD_NOREPEAT, MOD_SHIFT,
};
use windows::Win32::UI::Shell::{
    Shell_NotifyIconW, NIF_ICON, NIF_MESSAGE, NIF_TIP, NIM_ADD, NIM_DELETE, NOTIFYICONDATAW,
};
use windows::Win32::UI::WindowsAndMessaging::*;

const WIN_W: i32 = 680;
const WIN_H: i32 = 560;
const PILL_W: f32 = 540.0;
const PILL_MIN_H: f32 = 46.0;
/// Width (DIP) of the invisible resize band around the visible HUD frame; hit-tested
/// in WM_NCHITTEST as HTLEFT/HTRIGHT/HTTOP/HTBOTTOM (corners win over edges).
const EDGE_BAND: f32 = 8.0;
const ORB_R: f32 = 34.0;
const ORB_CY: f32 = 48.0;
const PILL_Y: f32 = 96.0;
// Status captions that describe an action; anything else is a message for the reply panel.
const ACTION_VERBS: &[&str] = &["Clicking", "Double-clicking", "Right-clicking", "Typing", "Pressing",
    "Scrolling", "Dragging", "Opening", "Looking", "Waiting", "Pointing", "Turning", "Holding", "Working",
    "Thinking", "Checking", "Finding", "Going", "Watching", "Reading", "Switching"];

fn action_word(cap: &str) -> Option<&'static str> {
    let first = cap.split_whitespace().next().unwrap_or("");
    ACTION_VERBS.iter().copied().find(|v| *v == first)
}

const WM_APP_UPDATE: u32 = WM_APP + 1;
const WM_APP_DUCK: u32 = WM_APP + 7;   // the agent needs to click under the bar
const WM_APP_FILM_TARGET: u32 = WM_APP + 8;   // NYX_FILM: open on this window (wparam), no focus taken
const WM_APP_FILM_FORM: u32 = WM_APP + 9;     // NYX_FILM: show the orb in a state (wparam, see handler)
const WM_APP_TRAY: u32 = WM_APP + 10;         // system tray icon callback
const TRAY_ICON_ID: u32 = 1;
const TRAY_CMD_TOGGLE: usize = 1001;
const TRAY_CMD_SETTINGS: usize = 1002;
const TRAY_CMD_QUIT: usize = 1003;

unsafe fn add_tray_icon(hwnd: HWND, hinst: HINSTANCE) {
    let icon = LoadIconW(Some(hinst), PCWSTR(1 as *const u16))
        .or_else(|_| LoadIconW(None, IDI_APPLICATION))
        .unwrap_or_default();
    let mut tip = [0u16; 128];
    for (i, c) in "Nyx (Ctrl+Space)".encode_utf16().take(127).enumerate() {
        tip[i] = c;
    }
    let nid = NOTIFYICONDATAW {
        cbSize: std::mem::size_of::<NOTIFYICONDATAW>() as u32,
        hWnd: hwnd,
        uID: TRAY_ICON_ID,
        uFlags: NIF_ICON | NIF_MESSAGE | NIF_TIP,
        uCallbackMessage: WM_APP_TRAY,
        hIcon: icon,
        szTip: tip,
        ..Default::default()
    };
    let _ = Shell_NotifyIconW(NIM_ADD, &nid);
}

unsafe fn remove_tray_icon(hwnd: HWND) {
    let nid = NOTIFYICONDATAW {
        cbSize: std::mem::size_of::<NOTIFYICONDATAW>() as u32,
        hWnd: hwnd,
        uID: TRAY_ICON_ID,
        ..Default::default()
    };
    let _ = Shell_NotifyIconW(NIM_DELETE, &nid);
}

/// NYX_FILM=1 (filming the launch video): the bar stays visible to screen recorders, never
/// takes focus, and is driven by posted messages (WM_APP_FILM_TARGET, then WM_CHAR), so a
/// film can run on another display while the user keeps working.
fn film() -> bool {
    std::env::var("NYX_FILM").map(|v| v == "1").unwrap_or(false)
}

/// The slate look (default since 12-19) is opaque: no desktop snapshot behind the bar.
fn glass_look() -> bool {
    std::env::var("NYX_BAR_LOOK").map(|v| v == "glass").unwrap_or(false)
}
const HOTKEY_TOGGLE: i32 = 1;
const HOTKEY_VOICE: i32 = 2;
const VK_SPACE: u32 = 0x20;
const VK_F8: u32 = 0x77;            // SLIP_HOTKEY_F8=1: F8 / Shift+F8 instead of Ctrl+Space / Ctrl+Shift+Space

/// The Permissions row's label for a stored value ("" is the default, Ask).
fn perms_label(stored: &str) -> &'static str {
    match stored.to_ascii_lowercase().as_str() { "never" => "Never", "auto" => "Go ahead", "bypass" => "Bypass", _ => "" }
}

fn hotkey_f8() -> bool {
    std::env::var("SLIP_HOTKEY_F8").map(|v| v == "1").unwrap_or(false)
}
fn orb_skin_id(name: &str) -> f32 {
    match name { "Alice" => 1.0, "Cortana" => 2.0, "Siri" => 3.0, "Alexa" => 4.0, "Google Assistant" => 5.0, "Bixby" => 6.0, _ => 0.0 }
}
const ORB_SKINS: [&str; 7] = ["Nyx", "Alice", "Cortana", "Siri", "Alexa", "Google Assistant", "Bixby"];
const VOICES: [&str; 30] = ["Zephyr", "Puck", "Charon", "Kore", "Fenrir", "Leda", "Orus", "Aoede",
    "Callirrhoe", "Autonoe", "Enceladus", "Iapetus", "Umbriel", "Algieba", "Despina", "Erinome",
    "Algenib", "Rasalgethi", "Laomedeia", "Achernar", "Alnilam", "Schedar", "Gacrux", "Pulcherrima",
    "Achird", "Zubenelgenubi", "Vindemiatrix", "Sadachbia", "Sadaltager", "Sulafat"];
const CF_UNICODETEXT: u32 = 13;
const CREATE_NO_WINDOW: u32 = 0x0800_0000;
const WDA_EXCLUDEFROMCAPTURE: WINDOW_DISPLAY_AFFINITY = WINDOW_DISPLAY_AFFINITY(0x11);

#[derive(Clone, Copy, PartialEq, Eq)]
enum HudState {
    Idle,
    Working,
    Done,
    Stopped,
}

struct Shared {
    state: HudState,
    voice_on: bool,
    caption: String,
    caption_at: Instant,
    activity: String,          // what it is doing right now: the small pill under the orb
    transcript: String,        // what it is saying: shown in the main reply panel
    transcript_at: Instant,
    card: bool,                // caption is the final answer: show it as the answer card
    question: String,
    choices: Vec<String>,
    pending_text: Vec<String>,
    proc: Option<Child>,
    warm: Option<(isize, Child)>,
    multi_spawned: usize,
    multi_children: Vec<Child>,
}

const KEY_SLOTS: &[(&str, &str, &str)] = &[
    ("Gemini key", "Nyx/Gemini", "GEMINI_API_KEY"),
    ("OpenAI key", "Nyx/OpenAI", "OPENAI_API_KEY"),
    ("Fireworks key", "Nyx/Fireworks", "FIREWORKS_API_KEY"),
    ("OpenRouter key", "Nyx/OpenRouter", "OPENROUTER_API_KEY"),
    ("xAI key", "Nyx/xAI", "XAI_API_KEY"),
];

fn has_cred(target: &str, env_var: &str) -> bool {
    if std::env::var(env_var).map(|v| !v.trim().is_empty()).unwrap_or(false) {
        return true;
    }
    use std::os::windows::process::CommandExt;
    let mut cmd = Command::new("cmdkey");
    cmd.args(["/list", target]).creation_flags(0x0800_0000);
    if let Ok(out) = cmd.output() {
        let s = String::from_utf8_lossy(&out.stdout);
        return s.contains(target);
    }
    false
}

fn save_cred(target: &str, value: &str) {
    use std::os::windows::process::CommandExt;
    let mut cmd = Command::new("cmdkey");
    cmd.creation_flags(0x0800_0000);
    if value.trim().is_empty() {
        cmd.args(["/delete", target]);
    } else {
        cmd.args([&format!("/generic:{target}"), "/user:nyx", &format!("/pass:{}", value.trim())]);
    }
    let _ = cmd.output();
}

struct App {
    hwnd: HWND,
    gfx: Gfx,
    dpi: f32,
    base_dpi: f32,
    widget_scale: f32,
    pos: (i32, i32),
    t0: Instant,
    last_frame: Instant,
    last_back: Instant,
    form: (u8, u8, Instant),
    visible: bool,
    editing: bool,
    input: String,
    caret_x: f32,
    hidden_from_capture: bool,
    click_through: bool,
    duck_until: Option<Instant>,
    // /settings: device lists, current picks, and clickable rows (rect, 0=mic 1=speaker, name).
    settings: Option<(Vec<String>, Vec<String>, String, String, String, String)>,
    settings_rows: Vec<(Rect, u8, String)>,   // (row rect, kind, "" = next / "<" = previous)
    choice_rects: Vec<(Rect, String)>,
    settings_scroll: usize,
    editing_key: Option<usize>,
    key_saved: [bool; 5],
    brain: String,
    voice_provider: String,                            // selected speech-to-speech provider
    mouse_speed: String,                               // Slow / Normal / Fast virtual cursor
    no_api_mode: String,                               // Auto / On / Off
    no_api_site: String,                               // selected public playground
    perms: String,                            // "" = Ask (3 s countdown), "Never", "Go ahead", "Bypass" (perms.py)
    orb_skin: String,
    devices: Arc<Mutex<(Vec<String>, Vec<String>)>>,
    mcp_plugins: Arc<Mutex<Vec<(String, String, String, bool)>>>, // (id, label, status, dangerous) for /settings
    target: Option<HWND>,
    cap_h: f32,
    pill_rect: Rect,
    input_rect: Rect,
    mic_rect: Rect,
    stop_rect: Rect,
    spk_rect: Rect,
    silent: bool,
    cap_rect: Rect,
    orb_rect: Rect,
    copy_rect: Rect,                  // answer card: Copy pill
    skin_prev_rect: Rect,
    skin_next_rect: Rect,
    lock_rect: Rect,
    resize_rect: Rect,
    resize_corners: [Rect; 4],
    frame_rect: Rect,                 // union of orb + pill + open panel: the WM_NCHITTEST resize frame
    settings_rect: Rect,
    orb_radius: f32,
    locked: bool,
    repeat_enabled: bool,
    bg_style: String,
    multi_window: bool,
    allow_user_clicks: bool,
    wake_word: bool,
    is_multi_child: bool,
    orb_pulse_at: Option<Instant>,
    idle_hint_from: String,
    idle_hint_to: String,
    idle_hint_started: Instant,
    idle_hint_due: Instant,
    idle_hint_index: u32,
    custom_pos: bool,
    drag_mode: u8, // 0 none, 1 move widget (HTCAPTION), 2 resize orb (icon), 3 resize widget (HT* edges/corners)
    drag_start: (i32, i32),
    drag_origin: (i32, i32),
    drag_radius: f32,
    drag_from_orb: bool,              // the HTCAPTION drag started on the orb: a still click toggles voice
    resize_hit: isize,                // HT* code that started a mode-3 resize, kept for cursor + delta signs
    resize_start_rect: (i32, i32, i32, i32), // window rect (x, y, w, h) when the resize grip was grabbed
    resize_start_scale: f32,
    copied_at: Option<Instant>,
    root_dir: PathBuf,
    shared: Arc<Mutex<Shared>>,
}

impl Drop for App {
    fn drop(&mut self) {
        if let Ok(mut shared) = self.shared.lock() {
            for child in shared.multi_children.drain(..) {
                kill_tree(child.id());
            }
        }
    }
}

/// Answer card text: "Headline — detail" (the model is asked for that shape).
fn split_answer(a: &str) -> (String, String) {
    let a = a.trim();
    for sep in [" \u{2014} ", "\n", " \u{2013} ", " - "] {
        if let Some(i) = a.find(sep) {
            let (h, d) = (a[..i].trim(), a[i + sep.len()..].trim());
            if !h.is_empty() && h.chars().count() <= 90 {
                return (h.to_string(), d.to_string());
            }
        }
    }
    (a.to_string(), String::new())
}

/// The key figure in a headline (a price), shown in its own tinted pill.
fn key_fact(h: &str) -> Option<String> {
    let cs: Vec<char> = h.chars().collect();
    let cur = |c: char| matches!(c, '\u{20AC}' | '$' | '\u{00A3}' | '\u{00A5}');
    let num = |c: char| c.is_ascii_digit() || c == ',' || c == '.';
    let i = cs.iter().position(|&c| cur(c))?;
    let (mut a, mut b) = (i, i + 1);
    if b < cs.len() && cs[b] == ' ' && b + 1 < cs.len() && cs[b + 1].is_ascii_digit() { b += 1; }
    while b < cs.len() && num(cs[b]) { b += 1; }
    if a > 0 && cs[a - 1] == ' ' && a >= 2 && cs[a - 2].is_ascii_digit() { a -= 1; }
    while a > 0 && num(cs[a - 1]) { a -= 1; }
    let s: String = cs[a..b].iter().collect::<String>().trim().trim_end_matches(['.', ',']).to_string();
    if s.chars().any(|c| c.is_ascii_digit()) { Some(s) } else { None }
}

fn set_clipboard(text: &str) {
    let wide: Vec<u16> = text.encode_utf16().chain(std::iter::once(0)).collect();
    unsafe {
        if OpenClipboard(None).is_err() { return; }
        let _ = EmptyClipboard();
        if let Ok(h) = GlobalAlloc(GMEM_MOVEABLE, wide.len() * 2) {
            let p = GlobalLock(h) as *mut u16;
            if !p.is_null() {
                std::ptr::copy_nonoverlapping(wide.as_ptr(), p, wide.len());
                let _ = GlobalUnlock(h);
                let _ = SetClipboardData(CF_UNICODETEXT, Some(HANDLE(h.0)));
            }
        }
        let _ = CloseClipboard();
    }
}

fn nyx_root() -> PathBuf {
    if let Ok(exe) = std::env::current_exe() {
        // The folder that holds nyx\v2_stream.py: the install folder, or the repo when
        // run from bar\target\release.
        for anc in exe.ancestors() {
            if anc.join("nyx").join("v2_stream.py").exists() {
                return anc.to_path_buf();
            }
        }
    }
    std::env::current_dir().unwrap_or_default()
}

/// MCP plugin rows for /settings, from the Python lazy manager's --status-json
/// (nyx/mcp_lazy.py): (id, label, status, dangerous). Empty when Python is absent.
fn fetch_mcp_plugins(py: &PathBuf, root: &PathBuf) -> Vec<(String, String, String, bool)> {
    let mut cmd = Command::new(py);
    cmd.current_dir(root)
        .arg(root.join("nyx").join("mcp_lazy.py"))
        .arg("--status-json")
        .creation_flags(CREATE_NO_WINDOW);
    let Ok(out) = cmd.output() else { return Vec::new() };
    let Ok(v) = serde_json::from_slice::<serde_json::Value>(&out.stdout) else { return Vec::new() };
    let Some(rows) = v.as_array() else { return Vec::new() };
    rows.iter().filter_map(|row| {
        let get = |k: &str| row.get(k).and_then(|x| x.as_str()).unwrap_or("").to_string();
        let id = get("id");
        if id.is_empty() { return None; }
        Some((id, get("label"), get("status"),
              row.get("dangerous").and_then(|x| x.as_bool()).unwrap_or(false)))
    }).collect()
}

fn is_skip_class(cls: &str) -> bool {
    matches!(
        cls,
        "CASCADIA_HOSTING_WINDOW_CLASS"
            | "ConsoleWindowClass"
            | "PseudoConsoleWindow"
            | "NyxRustHud"
            | "NyxWorkingOverlay"
            | "Progman"
            | "WorkerW"
            | "Shell_TrayWnd"
            | "Shell_SecondaryTrayWnd"
            | "Windows.UI.Core.CoreWindow"
    )
}

fn window_text(h: HWND) -> String {
    let mut buf = [0u16; 256];
    let n = unsafe { GetWindowTextW(h, &mut buf) };
    if n <= 0 {
        return String::new();
    }
    String::from_utf16_lossy(&buf[..n as usize])
}

fn window_class(h: HWND) -> String {
    let mut buf = [0u16; 128];
    let n = unsafe { GetClassNameW(h, &mut buf) };
    if n <= 0 {
        return String::new();
    }
    String::from_utf16_lossy(&buf[..n as usize])
}

fn pick_target(start: HWND, own: HWND) -> Option<HWND> {
    let mut h = start;
    for _ in 0..200 {
        if h.0.is_null() {
            return None;
        }
        unsafe {
            if h != own && IsWindowVisible(h).as_bool() && !IsIconic(h).as_bool() {
                let mut cloaked: i32 = 0;
                let _ = DwmGetWindowAttribute(
                    h,
                    DWMWA_CLOAKED,
                    &mut cloaked as *mut _ as *mut _,
                    std::mem::size_of::<i32>() as u32,
                );
                let owner = GetWindow(h, GW_OWNER).unwrap_or(HWND(std::ptr::null_mut()));
                if cloaked == 0 && owner.0.is_null() {
                    let cls = window_class(h);
                    let title = window_text(h);
                    if !title.is_empty() && !is_skip_class(&cls) {
                        return Some(h);
                    }
                }
            }
            h = GetWindow(h, GW_HWNDNEXT).unwrap_or(HWND(std::ptr::null_mut()));
        }
    }
    None
}

fn monitor_rect_of(h: Option<HWND>) -> (i32, i32, i32, i32) {
    unsafe {
        let mon = match h {
            Some(w) if !w.0.is_null() => MonitorFromWindow(w, MONITOR_DEFAULTTONEAREST),
            _ => MonitorFromPoint(POINT { x: 0, y: 0 }, MONITOR_DEFAULTTOPRIMARY),
        };
        let mut mi = MONITORINFO {
            cbSize: std::mem::size_of::<MONITORINFO>() as u32,
            ..Default::default()
        };
        if GetMonitorInfoW(mon, &mut mi).as_bool() {
            let r = mi.rcMonitor;
            return (r.left, r.top, r.right, r.bottom);
        }
    }
    (0, 0, 1920, 1080)
}

fn read_clipboard_text() -> Option<String> {
    unsafe {
        if OpenClipboard(None).is_err() {
            return None;
        }
        let mut out = None;
        if let Ok(h) = GetClipboardData(CF_UNICODETEXT) {
            let ptr = GlobalLock(HGLOBAL(h.0)) as *const u16;
            if !ptr.is_null() {
                let mut len = 0usize;
                while *ptr.add(len) != 0 && len < 4096 {
                    len += 1;
                }
                let s = String::from_utf16_lossy(std::slice::from_raw_parts(ptr, len));
                out = Some(s.replace(['\r', '\n'], " "));
                let _ = GlobalUnlock(HGLOBAL(h.0));
            }
        }
        let _ = CloseClipboard();
        out
    }
}

impl App {
    fn allow_focus(&self, on: bool) {
        unsafe {
            let ex = GetWindowLongW(self.hwnd, GWL_EXSTYLE);
            let next = if on {
                ex & !(WS_EX_NOACTIVATE.0 as i32)
            } else {
                ex | (WS_EX_NOACTIVATE.0 as i32)
            };
            SetWindowLongW(self.hwnd, GWL_EXSTYLE, next);
        }
    }

    fn give_back_focus(&self) {
        self.allow_focus(false);
        if film() {
            return;
        }
        if let Some(t) = self.target {
            unsafe {
                if IsWindow(Some(t)).as_bool() {
                    let _ = SetForegroundWindow(t);
                }
            }
        }
    }

    fn drop_warm(&self) {
        let mut sh = self.shared.lock().unwrap();
        if let Some((_, mut ch)) = sh.warm.take() {
            if let Some(mut stdin) = ch.stdin.take() {
                let _ = stdin.write_all(b"\n");
                let _ = stdin.flush();
            }
            kill_tree(ch.id());
        }
    }

    fn python_exe(&self) -> PathBuf {
        // A source checkout has .venv; the installer ships its own Python in python\.
        for p in [
            self.root_dir.join(".venv").join("Scripts").join("python.exe"),
            self.root_dir.join("python").join("python.exe"),
        ] {
            if p.exists() {
                return p;
            }
        }
        PathBuf::from("python.exe")
    }

    fn build_cmd(&self, target: Option<HWND>, voice: bool) -> Command {
        let rect = monitor_rect_of(target);
        let hwnd_arg = match target {
            Some(h) if !h.0.is_null() => (h.0 as isize).to_string(),
            _ => "desktop".to_string(),
        };
        let mut cmd = Command::new(self.python_exe());
        cmd.current_dir(&self.root_dir)
            .arg(self.root_dir.join("nyx").join("v2_stream.py"))
            .arg("--execute")
            .arg("--status-stdout")
            .arg("--hwnd")
            .arg(hwnd_arg)
            .arg("--display")
            .arg(format!("{},{},{},{}", rect.0, rect.1, rect.2, rect.3))
            .arg("--confirm")
            .arg(self.confirm_mode())
            .arg("--max-steps")
            .arg(if voice { "200" } else { "30" })
            .arg("--timeout")
            .arg(if voice { "900" } else { "240" })
            .env("PYTHONIOENCODING", "utf-8")
            .env("NYX_STEERING_HWND", format!("{}", self.hwnd.0 as isize))
            .env("SLIP_CURSOR_GLIDE", match self.mouse_speed.as_str() {
                "Slow" => "2.0",
                "Fast" => "0.65",
                _ => "1.0",
            })
            .env("SLIP_ALLOW_USER_CLICKS", if self.allow_user_clicks { "1" } else { "0" })
            .env("SLIP_CURSOR_PERSISTENT", if self.allow_user_clicks { "1" } else { "0" })
            .env("SLIP_WAKE_WORD", if voice && self.wake_word { "1" } else { "0" })
            .env("NYX_MULTITASK", if self.multi_window && !self.is_multi_child { "1" } else { "0" })
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .creation_flags(CREATE_NO_WINDOW);
        if voice {
            cmd.arg("--voice").arg("--speak");
        }
        cmd
    }

    fn prewarm(&self, target: Option<HWND>) {
        self.drop_warm();
        let mut cmd = self.build_cmd(target, false);
        if self.repeat_enabled { cmd.arg("--repeat"); }
        cmd.arg("--goal-stdin");
        if let Ok(ch) = cmd.spawn() {
            let tid = target.map(|h| h.0 as isize).unwrap_or(0);
            self.shared.lock().unwrap().warm = Some((tid, ch));
        }
    }

    /// Interactive controls that must stay HTCLIENT even inside the caption/resize zones:
    /// buttons, skin arrows, lock, orb-resize icon, input field, settings rows, choices.
    fn is_interactive(&self, x: f32, y: f32) -> bool {
        self.mic_rect.contains(x, y) || self.stop_rect.contains(x, y) || self.spk_rect.contains(x, y)
            || self.copy_rect.contains(x, y) || self.skin_prev_rect.contains(x, y)
            || self.skin_next_rect.contains(x, y) || self.lock_rect.contains(x, y)
            || self.resize_rect.contains(x, y) || self.settings_rect.contains(x, y)
            || self.input_rect.contains(x, y)
            || self.settings_rows.iter().any(|r| r.0.contains(x, y))
            || self.choice_rects.iter().any(|r| r.0.contains(x, y))
    }

    /// The one hit-test authority, called from WM_NCHITTEST (and WM_SETCURSOR / the
    /// click-through toggle). Coordinates are widget DIP, origin at the window corner.
    /// Priority: controls (HTCLIENT) -> resize corners/edges around the visible frame
    /// (HTTOPLEFT...HTBOTTOM) -> caption drag surface (orb, open panel background) ->
    /// the bar itself (HTCLIENT, click-to-type) -> HTTRANSPARENT everywhere else, so the
    /// empty 680x560 box never swallows clicks meant for the app below. No thick-frame
    /// style and no window region: the DirectComposition surface is premultiplied alpha, so
    /// outside the drawn shapes there is simply nothing to see or hit.
    fn hit_test(&self, x: f32, y: f32) -> isize {
        if self.is_interactive(x, y) {
            return HTCLIENT as isize;
        }
        if !self.locked {
            if self.resize_corners[0].contains(x, y) { return HTTOPLEFT as isize; }
            if self.resize_corners[1].contains(x, y) { return HTTOPRIGHT as isize; }
            if self.resize_corners[2].contains(x, y) { return HTBOTTOMLEFT as isize; }
            if self.resize_corners[3].contains(x, y) { return HTBOTTOMRIGHT as isize; }
            let fr = self.frame_rect;
            if fr.w > 1.0 && fr.h > 1.0 {
                let b = EDGE_BAND;
                let grow = 9.0; // corner grips are 18 DIP squares centred on the frame corners
                if (x - fr.x).abs() <= b && y > fr.y + grow && y < fr.y + fr.h - grow {
                    return HTLEFT as isize;
                }
                if (x - (fr.x + fr.w)).abs() <= b && y > fr.y + grow && y < fr.y + fr.h - grow {
                    return HTRIGHT as isize;
                }
                if (y - fr.y).abs() <= b && x > fr.x + grow && x < fr.x + fr.w - grow {
                    return HTTOP as isize;
                }
                if (y - (fr.y + fr.h)).abs() <= b && x > fr.x + grow && x < fr.x + fr.w - grow {
                    return HTBOTTOM as isize;
                }
            }
            if self.orb_rect.contains(x, y) || self.cap_rect.contains(x, y) {
                return HTCAPTION as isize;
            }
        }
        if self.pill_rect.contains(x, y) || self.cap_rect.contains(x, y) || self.orb_rect.contains(x, y) {
            HTCLIENT as isize
        } else {
            HTTRANSPARENT as isize
        }
    }

    /// End a capture drag/resize (WM_LBUTTONUP / WM_NCLBUTTONUP): a still click on the
    /// orb toggles voice, a real drag just moves; either way position/scale persist.
    fn finish_drag(&mut self) {
        if self.drag_mode == 0 {
            return;
        }
        let mut pt = POINT::default();
        unsafe { let _ = GetCursorPos(&mut pt); }
        let click = self.drag_mode == 1 && self.drag_from_orb
            && (pt.x - self.drag_start.0).abs() < 7
            && (pt.y - self.drag_start.1).abs() < 7;
        self.drag_mode = 0;
        self.drag_from_orb = false;
        self.resize_hit = 0;
        unsafe { let _ = ReleaseCapture(); }
        if click {
            self.orb_pulse_at = Some(Instant::now());
            self.toggle_voice();
        }
        self.persist_widget_settings();
        self.render();
    }

    /// Panel background plate: off by default ("None" style); NYX_BAR_PANEL_BACKDROP=1/0
    /// forces it on/off regardless of the saved Matte/Glass/Crystal choice.
    fn panel_backdrop_enabled(&self) -> bool {
        match std::env::var("NYX_BAR_PANEL_BACKDROP").ok().as_deref() {
            Some("1") => true,
            Some("0") => false,
            _ => self.bg_style != "None",
        }
    }

    fn stop_running(&self) {
        let mut sh = self.shared.lock().unwrap();
        sh.voice_on = false;
        sh.pending_text.clear();
        sh.question.clear();
        sh.choices.clear();
        if let Some(ref mut ch) = sh.proc {
            if let Some(ref mut stdin) = ch.stdin {
                let _ = stdin.write_all(b"stop\n");
                let _ = stdin.flush();
            }
            // Mic off must mean mic off: end the whole process tree now (the venv python is a
            // launcher whose child kept running, and listening, after a polite "stop").
            kill_tree(ch.id());
        }
        // Back to the prompt straight away so the user can type the next thing.
        sh.state = HudState::Idle;
        sh.caption = String::new();
        sh.caption_at = Instant::now();
        sh.activity = String::new();
        sh.transcript.clear();
        sh.transcript_at = Instant::now();
    }

    fn show_bar(&mut self) {
        unsafe {
            let fg = GetForegroundWindow();
            if !film() && !fg.0.is_null() && fg != self.hwnd {
                self.target = pick_target(fg, self.hwnd);
            }
            // Follow active monitor
            let mr = monitor_rect_of(self.target);
            let scale = self.dpi / 96.0;
            let px_w = (WIN_W as f32 * scale).round() as i32;
            let px_h = (WIN_H as f32 * scale).round() as i32;
            let nx = if self.custom_pos { self.pos.0 } else { mr.0 + (mr.2 - mr.0 - px_w) / 2 };
            let ny = if self.custom_pos { self.pos.1 } else { mr.1 + 8 };
            if (nx, ny) != self.pos {
                self.pos = (nx, ny);
                let _ = SetWindowPos(
                    self.hwnd,
                    Some(HWND_TOPMOST),
                    nx,
                    ny,
                    px_w,
                    px_h,
                    SWP_NOACTIVATE | SWP_NOSIZE,
                );
            }
            self.grab_backdrop();
            self.last_back = Instant::now();
            self.visible = true;
            let _ = ShowWindow(self.hwnd, SW_SHOW);
            let (st, voice) = {
                let sh = self.shared.lock().unwrap();
                (sh.state, sh.voice_on)
            };
            if !voice && st != HudState::Working {
                self.editing = true;
                {
                    // Opening the bar starts fresh: no old answer, open settings or stale
                    // caption from last time (a running task keeps its live status).
                    let mut sh = self.shared.lock().unwrap();
                    sh.state = HudState::Idle;
                    sh.caption = String::new();
                    sh.activity = String::new();
                    sh.transcript = String::new();
                    sh.card = false;
                }
                self.settings = None;
                self.input.clear();
                self.cap_h = 0.0;
                self.copied_at = None;
                // The Python agent imports the screen/audio stack. Keep that warm-up off the
                // first user interaction: the process is started at app launch instead.
                if !film() {
                    self.allow_focus(true);
                    let _ = SetForegroundWindow(self.hwnd);
                    let _ = SetFocus(Some(self.hwnd));
                }
            }
        }
    }

    fn dismiss(&mut self) {
        self.editing = false;
        self.drop_warm();
        self.visible = false;
        self.allow_focus(false);
        unsafe {
            let _ = ShowWindow(self.hwnd, SW_HIDE);
        }
        self.give_back_focus();
    }

    fn toggle_bar(&mut self) {
        let vis = unsafe { IsWindowVisible(self.hwnd).as_bool() };
        if !self.visible || !vis {
            self.show_bar();
            return;
        }
        let running = self.shared.lock().unwrap().proc.is_some();
        if running {
            self.stop_running();
        }
        self.dismiss();
    }

    /// Speaker button: silent mode shows replies as text only. Saved for next time, and a
    /// running voice session is told at once.
    fn persist_widget_settings(&self) {
        let path = self.settings_path();
        let mut v: serde_json::Value = std::fs::read_to_string(&path).ok()
            .and_then(|t| serde_json::from_str(&t).ok()).filter(|v: &serde_json::Value| v.is_object())
            .unwrap_or(serde_json::json!({}));
        v["widget_locked"] = self.locked.into();
        v["orb_radius"] = self.orb_radius.into();
        v["widget_scale"] = self.widget_scale.into();
        v["repeat_enabled"] = self.repeat_enabled.into();
        v["bg_style"] = self.bg_style.clone().into();
        v["multi_window"] = self.multi_window.into();
        v["allow_user_clicks"] = self.allow_user_clicks.into();
        v["wake_word"] = self.wake_word.into();
        if self.custom_pos && !self.is_multi_child {
            v["widget_x"] = self.pos.0.into();
            v["widget_y"] = self.pos.1.into();
        }
        let _ = std::fs::write(path, serde_json::to_string_pretty(&v).unwrap_or_default());
    }

    fn sync_multi_windows(&mut self) {
        // Multi-task mode is demand-driven: a second Nyx window is created only
        // when the Live agent explicitly splits off an independent subtask.
        if !self.multi_window {
            if let Ok(mut shared) = self.shared.lock() {
                for child in shared.multi_children.drain(..) {
                    kill_tree(child.id());
                }
            }
        }
    }

    fn toggle_silent(&mut self) {
        self.silent = !self.silent;
        let path = self.settings_path();
        let mut cur: serde_json::Value = std::fs::read_to_string(&path).ok()
            .and_then(|t| serde_json::from_str(&t).ok()).unwrap_or(serde_json::json!({}));
        cur["silent"] = serde_json::Value::Bool(self.silent);
        let _ = std::fs::write(&path, serde_json::to_string_pretty(&cur).unwrap_or_default());
        let mut sh = self.shared.lock().unwrap();
        if let Some(ref mut ch) = sh.proc {
            if let Some(ref mut stdin) = ch.stdin {
                let _ = stdin.write_all(if self.silent { b"mute\n" } else { b"unmute\n" });
                let _ = stdin.flush();
            }
        }
    }

    fn toggle_voice(&mut self) {
        let active = {
            let sh = self.shared.lock().unwrap();
            sh.voice_on || sh.proc.is_some()
        };
        if active {
            self.stop_running();
            return;
        }
        self.drop_warm();
        self.editing = false;
        self.allow_focus(false);
        unsafe {
            let fg = GetForegroundWindow();
            if !fg.0.is_null() && fg != self.hwnd {
                self.target = pick_target(fg, self.hwnd);
            }
            self.visible = true;
            let _ = ShowWindow(self.hwnd, SW_SHOWNOACTIVATE);
        }
        {
            let mut sh = self.shared.lock().unwrap();
            sh.voice_on = true;
            sh.state = HudState::Working;
            sh.caption = String::new();
            sh.caption_at = Instant::now();
            sh.activity = String::new();
            sh.transcript = String::new();
            sh.transcript_at = Instant::now();
            sh.pending_text.clear();
        }
        self.input.clear();
        self.spawn_run(String::new(), self.target, true);
    }

    fn skin_prompt_text(&self) -> String {
        let ask = match self.orb_skin.as_str() {
            "Alice" => "Ask Alice",
            "Cortana" => "Ask Cortana",
            "Siri" => "Ask Siri",
            "Alexa" => "Ask Alexa",
            "Google Assistant" => "Ask Google",
            "Bixby" => "Ask Bixby",
            _ => "Ask Nyx",
        };
        format!("{}…  ({})", ask,
            if hotkey_f8() { "F8 · settings" } else { "Ctrl+Space · settings" })
    }

    fn next_idle_hint_text(&self) -> String {
        let local = unsafe { GetLocalTime() };
        let days = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
        let day = days.get(local.wDayOfWeek as usize).copied().unwrap_or("Today");
        let username = std::env::var("USERNAME").unwrap_or_else(|_| "friend".to_string());
        let username: String = username.trim().chars().take(24).collect();
        let greeting_name = if username.is_empty() { "friend" } else { username.as_str() };
        const FUN_FACTS: [&str; 3] = [
            "Tiny fact: an octopus has three hearts.",
            "Tiny fact: a day on Venus is longer than its year.",
            "Tiny fact: bananas are berries; strawberries are not.",
        ];
        match self.idle_hint_index % 4 {
            1 => format!("Time now: {:02}:{:02} · {}", local.wHour, local.wMinute, day),
            2 => format!("Have a nice day, {}!", greeting_name),
            3 => FUN_FACTS[((self.idle_hint_index / 4) as usize) % FUN_FACTS.len()].to_string(),
            _ => self.skin_prompt_text(),
        }
    }

    fn idle_hint_text(&mut self) -> String {
        let now = Instant::now();
        if self.idle_hint_to.is_empty() {
            self.idle_hint_to = self.skin_prompt_text();
            self.idle_hint_from = String::new();
            // The first hint should be visible immediately; only subsequent rotations animate erasing.
            self.idle_hint_started = now.checked_sub(Duration::from_secs(5)).unwrap_or(now);
            let jitter = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap_or_default().subsec_nanos();
            self.idle_hint_due = now + Duration::from_secs(300 + (jitter % 301) as u64);
        } else if now >= self.idle_hint_due {
            self.idle_hint_from = self.idle_hint_to.clone();
            self.idle_hint_index = self.idle_hint_index.wrapping_add(1);
            self.idle_hint_to = self.next_idle_hint_text();
            self.idle_hint_started = now;
            let jitter = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap_or_default().subsec_nanos();
            self.idle_hint_due = now + Duration::from_secs(300 + (jitter % 301) as u64);
        }

        // Erase the previous hint quickly, then type the replacement one character at a time.
        let from: Vec<char> = self.idle_hint_from.chars().collect();
        let to: Vec<char> = self.idle_hint_to.chars().collect();
        let elapsed_ms = now.saturating_duration_since(self.idle_hint_started).as_millis();
        let erase_ms = from.len() as u128 * 16;
        if elapsed_ms < erase_ms {
            let removed = (elapsed_ms / 16) as usize;
            return from[..from.len().saturating_sub(removed)].iter().collect();
        }
        let typed = ((elapsed_ms - erase_ms) / 25).min(to.len() as u128) as usize;
        to[..typed].iter().collect()
    }

    /// The glass refracts the desktop behind it, never itself: hide from capture for the grab.
    fn grab_backdrop(&mut self) {
        if !glass_look() {
            return;
        }
        unsafe { let _ = SetWindowDisplayAffinity(self.hwnd, WDA_EXCLUDEFROMCAPTURE); }
        self.gfx.capture_backdrop(self.pos.0, self.pos.1, self.gfx.size.0, self.gfx.size.1);
        if !self.hidden_from_capture {
            unsafe { let _ = SetWindowDisplayAffinity(self.hwnd, WDA_NONE); }
        }
    }

    /// Sends, deletes and payments, from Permissions in /settings (or the installer):
    /// Ask = "going ahead in 3 s, stop to cancel", Never = refuse and say so, Go ahead / Bypass = no pause.
    /// SLIP_CONFIRM overrides it (block, countdown, auto).
    fn confirm_mode(&self) -> &'static str {
        if let Ok(v) = std::env::var("SLIP_CONFIRM") {
            match v.as_str() { "block" => return "block", "auto" => return "auto", "countdown" => return "countdown", _ => {} }
        }
        let cur: serde_json::Value = std::fs::read_to_string(self.settings_path()).ok()
            .and_then(|t| serde_json::from_str(&t).ok()).unwrap_or(serde_json::json!({}));
        match perms_label(cur.get("permissions").and_then(|x| x.as_str()).unwrap_or("")) {
            "Never" => "block",
            "Go ahead" | "Bypass" => "auto",
            _ => "countdown",
        }
    }

    fn settings_path(&self) -> PathBuf {
        self.root_dir.join("results").join("settings.json")
    }

    fn refresh_devices(&self) {
        let devices = self.devices.clone();
        let py = self.python_exe();
        let root = self.root_dir.clone();
        std::thread::spawn(move || {
            let mut cmd = Command::new(py);
            cmd.current_dir(&root).args(["nyx\\voice.py", "--list-devices"]);
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(0x0800_0000);
            if let Ok(out) = cmd.output() {
                if let Ok(v) = serde_json::from_slice::<serde_json::Value>(&out.stdout) {
                    let names = |k: &str| -> Vec<String> {
                        v.get(k).and_then(|x| x.as_array())
                            .map(|a| a.iter().filter_map(|s| s.as_str().map(String::from)).collect())
                            .unwrap_or_default()
                    };
                    *devices.lock().unwrap() = (names("mic"), names("speaker"));
                }
            }
        });
    }

    fn refresh_mcp_plugins(&self) {
        let shared = self.mcp_plugins.clone();
        let py = self.python_exe();
        let root = self.root_dir.clone();
        std::thread::spawn(move || {
            let rows = fetch_mcp_plugins(&py, &root);
            if !rows.is_empty() {
                *shared.lock().unwrap() = rows;
            }
        });
    }

    /// One click on an MCP plugin row: download when missing, enable when installed
    /// but off, disable when active. Runs through the Python manager in the
    /// background (install may take a while); the click itself is the operator's
    /// confirmation, hence --yes even for dangerous plugins.
    fn mcp_plugin_action(&self, plugin_id: String, status: String) {
        let action = match status.as_str() {
            "active" => "disable",
            "installed_disabled" => "enable",
            "installing" => return,
            _ => "install",
        };
        let shared = self.mcp_plugins.clone();
        let py = self.python_exe();
        let root = self.root_dir.clone();
        std::thread::spawn(move || {
            use std::os::windows::process::CommandExt;
            let mut cmd = Command::new(&py);
            cmd.current_dir(&root)
                .arg(root.join("nyx").join("mcp_lazy.py"))
                .args([action, &plugin_id, "--yes"])
                .creation_flags(CREATE_NO_WINDOW);
            let _ = cmd.output();
            let rows = fetch_mcp_plugins(&py, &root);
            if !rows.is_empty() {
                *shared.lock().unwrap() = rows;
            }
        });
    }

    fn refresh_key_status(&mut self) {
        for (i, (_, target, env_var)) in KEY_SLOTS.iter().enumerate() {
            self.key_saved[i] = has_cred(target, env_var);
        }
        let py = self.python_exe();
        let root = self.root_dir.clone();
        std::thread::spawn(move || {
            use std::os::windows::process::CommandExt;
            let mut cmd = Command::new(py);
            cmd.current_dir(&root).args(["nyx\\brains.py", "--write-options"]).creation_flags(0x0800_0000);
            let _ = cmd.output();
        });
    }

    fn open_settings(&mut self) {
        let cur: serde_json::Value = std::fs::read_to_string(self.settings_path()).ok()
            .and_then(|t| serde_json::from_str(&t).ok()).unwrap_or(serde_json::json!({}));
        let get = |k: &str| cur.get(k).and_then(|x| x.as_str()).unwrap_or("").to_string();
        self.orb_skin = {
            let skin = get("orb_skin");
            if ORB_SKINS.contains(&skin.as_str()) { skin } else { "Nyx".to_string() }
        };
        self.settings = Some((Vec::new(), Vec::new(), get("mic"), get("speaker"), get("voice"), self.orb_skin.clone()));
        self.settings_scroll = 0;
        self.editing_key = None;
        self.brain = get("brain");
        self.voice_provider = get("voice_provider");
        if self.voice_provider.is_empty() { self.voice_provider = "Gemini Live".to_string(); }
        self.mouse_speed = match get("mouse_speed").as_str() {
            "Slow" => "Slow".to_string(), "Fast" => "Fast".to_string(), _ => "Normal".to_string(),
        };
        self.no_api_mode = match get("no_api_mode").to_lowercase().as_str() {
            "on" => "On".to_string(), "off" => "Off".to_string(), _ => "Auto".to_string(),
        };
        self.no_api_site = match get("no_api_site").as_str() {
            "Qwen" => "Qwen".to_string(),
            "Google AI Mode" => "Google AI Mode".to_string(),
            _ => "DeepSeek".to_string(),
        };
        self.perms = perms_label(&get("permissions")).to_string();
        self.refresh_devices();
        self.refresh_mcp_plugins();
        self.refresh_key_status();
    }

    /// Step a setting to the next (or previous) choice; "" in the list is the default.
    fn cycle_setting(&mut self, kind: u8, back: bool) {
        if kind >= 30 {
            // MCP plugin row: download / enable / disable in the background.
            let idx = (kind - 30) as usize;
            let snap = self.mcp_plugins.lock().map(|v| v.clone()).unwrap_or_default();
            if let Some((id, _label, status, _dangerous)) = snap.get(idx) {
                let (id, status) = (id.clone(), status.clone());
                self.mcp_plugin_action(id, status);
                self.refresh_mcp_plugins();
            }
            return;
        }
        if kind >= 20 {
            let idx = (kind - 20) as usize;
            if idx < KEY_SLOTS.len() {
                self.editing_key = Some(idx);
                self.input.clear();
                self.editing = true;
                self.allow_focus(true);
                unsafe {
                    let _ = SetForegroundWindow(self.hwnd);
                    let _ = SetFocus(Some(self.hwnd));
                }
            }
            return;
        }
        let (mics, spk) = self.devices.lock().unwrap().clone();
        let voices: Vec<String> = VOICES.iter().map(|s| s.to_string()).collect();
        let skins: Vec<String> = ORB_SKINS.iter().map(|s| s.to_string()).collect();
        let Some(st) = self.settings.as_ref() else { return };
        let brains: Vec<String> = std::fs::read_to_string(self.root_dir.join("results").join("brain_options.json")).ok()
            .and_then(|t| serde_json::from_str::<Vec<String>>(&t).ok())
            .map(|v| v.into_iter().skip(1).collect())
            .unwrap_or_default();
        let (list, cur) = match kind {
            0 => (mics, st.2.clone()), 1 => (spk, st.3.clone()),
            2 => (voices, st.4.clone()), 3 => (brains, self.brain.clone()),
            4 => (vec!["Never".to_string(), "Go ahead".to_string(), "Bypass".to_string()], self.perms.clone()),
            5 => (skins, st.5.clone()),
            6 => (vec!["Gemini Live".to_string(), "OpenAI Realtime".to_string(), "Grok Voice".to_string()], self.voice_provider.clone()),
            7 => (vec!["None".to_string(), "Matte".to_string(), "Glass".to_string(), "Crystal".to_string()], self.bg_style.clone()),
            8 => (vec!["Off".to_string(), "On".to_string()], if self.repeat_enabled { "On" } else { "Off" }.to_string()),
            9 => (vec!["Off".to_string(), "On".to_string()], if self.multi_window { "On" } else { "Off" }.to_string()),
            10 => (vec!["Off".to_string(), "On".to_string()], if self.allow_user_clicks { "On" } else { "Off" }.to_string()),
            11 => (vec!["Off".to_string(), "On".to_string()], if self.wake_word { "On" } else { "Off" }.to_string()),
            12 => (vec!["Auto".to_string(), "On".to_string(), "Off".to_string()], self.no_api_mode.clone()),
            13 => (vec!["DeepSeek".to_string(), "Qwen".to_string(), "Google AI Mode".to_string()], self.no_api_site.clone()),
            14 => (vec!["Slow".to_string(), "Normal".to_string(), "Fast".to_string()], self.mouse_speed.clone()),
            _ => return,
        };
        let mut all = if matches!(kind, 5 | 6 | 7 | 8 | 9 | 10 | 11 | 12 | 13 | 14) { Vec::new() } else { vec![String::new()] };
        all.extend(list);
        let i = all.iter().position(|x| *x == cur).unwrap_or(0);
        let n = all.len();
        let j = if back { (i + n - 1) % n } else { (i + 1) % n };
        self.pick_setting(kind, all[j].clone());
    }

    fn pick_setting(&mut self, kind: u8, name: String) {
        let path = self.settings_path();
        if let Some(st) = self.settings.as_mut() {
            match kind {
                0 => st.2 = name, 1 => st.3 = name, 2 => st.4 = name,
                3 => self.brain = name, 4 => self.perms = name,
                5 => { st.5 = name.clone(); self.orb_skin = name; },
                6 => self.voice_provider = name,
                7 => self.bg_style = name,
                8 => self.repeat_enabled = name == "On",
                9 => self.multi_window = name == "On",
                10 => self.allow_user_clicks = name == "On",
                11 => self.wake_word = name == "On",
                12 => self.no_api_mode = name,
                13 => self.no_api_site = name,
                14 => self.mouse_speed = name,
                _ => return,
            }
            let mut v: serde_json::Value = std::fs::read_to_string(&path).ok()
                .and_then(|t| serde_json::from_str(&t).ok()).filter(|v: &serde_json::Value| v.is_object())
                .unwrap_or(serde_json::json!({}));
            v["mic"] = st.2.clone().into();
            v["speaker"] = st.3.clone().into();
            v["voice"] = st.4.clone().into();
            v["orb_skin"] = st.5.clone().into();
            v["brain"] = self.brain.clone().into();
            v["voice_provider"] = self.voice_provider.clone().into();
            v["no_api_mode"] = self.no_api_mode.to_lowercase().into();
            v["no_api_site"] = self.no_api_site.clone().into();
            v["permissions"] = (match self.perms.as_str() { "Never" => "never", "Go ahead" => "auto", "Bypass" => "bypass", _ => "ask" }).into();
            v["mouse_speed"] = self.mouse_speed.clone().into();
            let _ = std::fs::write(&path, serde_json::to_string_pretty(&v).unwrap_or_default());
        } else {
            return;
        }
        self.persist_widget_settings();
        if matches!(kind, 8 | 9 | 10 | 11 | 12 | 13 | 14) {
            self.drop_warm();
            self.prewarm(self.target);
        }
        if kind == 9 { self.sync_multi_windows(); }
    }

    fn save_skin(&mut self, next: &str) {
        if !ORB_SKINS.contains(&next) { return; }
        self.orb_skin = next.to_string();
        if self.idle_hint_to.starts_with("Ask ") {
            self.idle_hint_from = self.idle_hint_to.clone();
            self.idle_hint_to = self.skin_prompt_text();
            self.idle_hint_started = Instant::now();
        }
        let path = self.settings_path();
        let mut v: serde_json::Value = std::fs::read_to_string(&path).ok()
            .and_then(|t| serde_json::from_str(&t).ok())
            .filter(|v: &serde_json::Value| v.is_object())
            .unwrap_or(serde_json::json!({}));
        v["orb_skin"] = self.orb_skin.clone().into();
        let _ = std::fs::write(path, serde_json::to_string_pretty(&v).unwrap_or_default());
        if let Some(st) = self.settings.as_mut() { st.5 = self.orb_skin.clone(); }
    }

    fn cycle_skin(&mut self, back: bool) {
        let i = ORB_SKINS.iter().position(|s| *s == self.orb_skin).unwrap_or(0);
        let n = ORB_SKINS.len();
        let j = if back { (i + n - 1) % n } else { (i + 1) % n };
        self.save_skin(ORB_SKINS[j]);
    }

    fn save_provider(&mut self, provider: &str) {
        if !["Gemini Live", "OpenAI Realtime", "Grok Voice"].contains(&provider) { return; }
        self.voice_provider = provider.to_string();
        let path = self.settings_path();
        let mut v: serde_json::Value = std::fs::read_to_string(&path).ok()
            .and_then(|t| serde_json::from_str(&t).ok())
            .filter(|v: &serde_json::Value| v.is_object())
            .unwrap_or(serde_json::json!({}));
        v["voice_provider"] = self.voice_provider.clone().into();
        let _ = std::fs::write(path, serde_json::to_string_pretty(&v).unwrap_or_default());
    }

    fn submit(&mut self) {
        if let Some(ki) = self.editing_key.take() {
            let val = self.input.trim().to_string();
            self.input.clear();
            if let Some((_, target, _)) = KEY_SLOTS.get(ki) {
                save_cred(target, &val);
            }
            self.refresh_key_status();
            return;
        }
        let goal = self.input.trim().to_string();
        if goal.eq_ignore_ascii_case("/settings") {
            self.input.clear();
            if self.settings.is_some() { self.settings = None; } else { self.open_settings(); }
            return;
        }
        let skin_command = goal.to_ascii_lowercase();
        if skin_command == "/skin next" || skin_command == "/skin +" || skin_command == "next skin" || skin_command == "следующий скин" {
            self.cycle_skin(false); self.input.clear(); self.editing = false; self.give_back_focus(); return;
        }
        if skin_command == "/skin prev" || skin_command == "/skin -" || skin_command == "previous skin" || skin_command == "предыдущий скин" {
            self.cycle_skin(true); self.input.clear(); self.editing = false; self.give_back_focus(); return;
        }
        if let Some(name) = goal.strip_prefix("/skin ") {
            let found = ORB_SKINS.iter().find(|s| s.eq_ignore_ascii_case(name.trim())).copied();
            if let Some(name) = found { self.save_skin(name); }
            self.input.clear(); self.editing = false; self.give_back_focus(); return;
        }
        if let Some(name) = goal.strip_prefix("/provider ") {
            let provider = match name.trim().to_ascii_lowercase().as_str() {
                "gemini" | "gemini live" => Some("Gemini Live"),
                "openai" | "openai realtime" => Some("OpenAI Realtime"),
                "grok" | "grok voice" | "xai" => Some("Grok Voice"),
                _ => None,
            };
            if let Some(provider) = provider { self.save_provider(provider); }
            self.input.clear(); self.editing = false; self.give_back_focus(); return;
        }
        if goal.is_empty() {
            self.settings = None;
            self.editing = false;
            if !self.shared.lock().unwrap().voice_on { self.drop_warm(); }
            self.give_back_focus();
            return;
        }
        let live_text = {
            let mut sh = self.shared.lock().unwrap();
            if sh.voice_on || sh.state == HudState::Working {
                let clean = goal.replace('\r', " ").replace('\n', " ").trim().to_string();
                let sent = sh.proc.as_mut()
                    .and_then(|ch| ch.stdin.as_mut())
                    .map(|stdin| writeln!(stdin, "text {}", clean).and_then(|_| stdin.flush()).is_ok())
                    .unwrap_or(false);
                if !sent { sh.pending_text.push(clean.clone()); }
                sh.transcript = format!("Steering: {}", clean);
                sh.transcript_at = Instant::now();
                sh.caption.clear();
                sh.card = false;
                true
            } else { false }
        };
        if live_text || !self.repeat_enabled {
            self.input.clear();
        }
        self.editing = false;
        self.give_back_focus();
        if live_text { return; }
        self.settings = None;
        let where_str = match self.target {
            Some(h) if unsafe { IsWindow(Some(h)).as_bool() } => {
                let t = window_text(h);
                if t.chars().count() > 48 { format!("{}…", t.chars().take(48).collect::<String>()) } else { t }
            }
            _ => "the desktop".to_string(),
        };
        {
            let mut sh = self.shared.lock().unwrap();
            sh.state = HudState::Working;
            let _ = where_str;
            sh.caption = String::new();
            sh.caption_at = Instant::now();
            sh.activity = "Working".to_string();
            sh.transcript = String::new();
        }
        self.spawn_run(goal, self.target, false);
    }

    fn spawn_run(&self, goal: String, target: Option<HWND>, voice: bool) {
        let shared = Arc::clone(&self.shared);
        let root_dir = self.root_dir.clone();
        let hwnd_raw = self.hwnd.0 as isize;
        let tid = target.map(|h| h.0 as isize).unwrap_or(0);
        let mut cmd = self.build_cmd(target, voice);
        if !voice {
            if self.repeat_enabled { cmd.arg("--repeat"); }
            cmd.arg(&goal);
        } else {
            cmd.arg("");
        }

        std::thread::spawn(move || {
            let post = || unsafe {
                let _ = PostMessageW(Some(HWND(hwnd_raw as *mut _)), WM_APP_UPDATE, WPARAM(0), LPARAM(0));
            };
            let child_opt = {
                let mut sh = shared.lock().unwrap();
                let mut reused = None;
                if !voice {
                    if let Some((wtid, mut wch)) = sh.warm.take() {
                        let mut ok_warm = false;
                        if wtid == tid && wch.try_wait().ok().flatten().is_none() {
                            if let Some(ref mut stdin) = wch.stdin {
                                let clean = goal.replace('\n', " ") + "\n";
                                ok_warm = stdin.write_all(clean.as_bytes()).is_ok() && stdin.flush().is_ok();
                            }
                        }
                        if ok_warm {
                            reused = Some(wch);
                        } else {
                            let _ = wch.kill();
                        }
                    }
                }
                match reused.or_else(|| cmd.spawn().ok()) {
                    Some(mut ch) => {
                        if !sh.pending_text.is_empty() {
                            if let Some(stdin) = ch.stdin.as_mut() {
                                for text in std::mem::take(&mut sh.pending_text) {
                                    let _ = writeln!(stdin, "text {}", text);
                                }
                                let _ = stdin.flush();
                            }
                        }
                        let stdout = ch.stdout.take();
                        sh.proc = Some(ch);
                        stdout
                    }
                    None => None,
                }
            };

            let mut status = String::from("stopped");
            let mut new_reply = true;
            let mut answer = String::new();
            let log_path = root_dir.join("results").join("launcher.log");
            let mut log_file = std::fs::OpenOptions::new().create(true).append(true).open(log_path).ok();
            if let Some(ref mut f) = log_file {
                let _ = writeln!(f, "\n=== [rust-hud] {:?}", goal);
            }

            if let Some(stdout) = child_opt {
                let reader = BufReader::new(stdout);
                for line in reader.lines().map_while(Result::ok) {
                    if let Some(ref mut f) = log_file {
                        let _ = writeln!(f, "{line}");
                    }
                    if let Some(rest) = line.strip_prefix("@@next_task ") {
                        if let Ok(payload) = serde_json::from_str::<serde_json::Value>(rest) {
                            let task = payload.get("task").and_then(|v| v.as_str()).unwrap_or("").trim().to_string();
                            let context = payload.get("context").and_then(|v| v.as_str()).unwrap_or("").to_string();
                            if !task.is_empty() {
                                let permitted = {
                                    let mut sh = shared.lock().unwrap();
                                    sh.multi_children.retain_mut(|child| {
                                        matches!(child.try_wait(), Ok(None))
                                    });
                                    sh.multi_spawned = sh.multi_children.len();
                                    if sh.multi_spawned < 1 {
                                        sh.multi_spawned += 1;
                                        true
                                    } else {
                                        false
                                    }
                                };
                                if permitted {
                                    let launched = std::env::current_exe().ok().and_then(|exe| {
                                        Command::new(exe)
                                            .env("NYX_MULTITASK_CHILD", "1")
                                            .env("NYX_INITIAL_TASK", task.chars().take(2000).collect::<String>())
                                            .env("NYX_TASK_CONTEXT", context.chars().take(5000).collect::<String>())
                                            .creation_flags(CREATE_NO_WINDOW)
                                            .spawn().ok()
                                    });
                                    if let Some(child) = launched {
                                        let pid = child.id();
                                        shared.lock().unwrap().multi_children.push(child);
                                        if let Some(ref mut f) = log_file {
                                            let _ = writeln!(f, "[multitask] opened Nyx child pid={} task={}", pid, task.chars().take(120).collect::<String>());
                                        }
                                    } else {
                                        // Release the reserved slot so a later independent subtask can retry.
                                        {
                                            let mut sh = shared.lock().unwrap();
                                            sh.multi_spawned = sh.multi_children.len();
                                        }
                                        if let Some(ref mut f) = log_file {
                                            let _ = writeln!(f, "[multitask] failed to launch child for task={}", task.chars().take(120).collect::<String>());
                                        }
                                    }
                                } else if let Some(ref mut f) = log_file {
                                    let _ = writeln!(f, "[multitask] child limit reached; ignored task={}", task.chars().take(120).collect::<String>());
                                }
                            }
                        }
                    } else if let Some(rest) = line.strip_prefix("@@status ") {
                        if let Ok(v) = serde_json::from_str::<serde_json::Value>(rest) {
                            let state_name = v.get("state").and_then(|x| x.as_str()).unwrap_or("");
                            if state_name == "question" {
                                let q = v.get("question").and_then(|x| x.as_str()).unwrap_or("").trim().to_string();
                                let choices: Vec<String> = v.get("choices").and_then(|x| x.as_array())
                                    .into_iter().flatten()
                                    .filter_map(|x| x.as_str().map(str::trim).filter(|s| !s.is_empty()).map(str::to_string))
                                    .take(4).collect();
                                let mut sh = shared.lock().unwrap();
                                if q.chars().count() >= 2 && choices.len() >= 2 {
                                    sh.question = q.chars().take(240).collect();
                                    sh.choices = choices.into_iter().map(|s| s.chars().take(48).collect()).collect();
                                } else {
                                    sh.question.clear();
                                    sh.choices.clear();
                                }
                                sh.caption.clear();
                                sh.card = false;
                                sh.caption_at = Instant::now();
                                drop(sh);
                                post();
                                continue;
                            }
                            {
                                let mut sh = shared.lock().unwrap();
                                sh.question.clear();
                                sh.choices.clear();
                            }
                            if let Some(cap) = v.get("caption").and_then(|x| x.as_str()) {
                                let st = v.get("state").and_then(|x| x.as_str()).unwrap_or("");
                                if !cap.is_empty() && !cap.starts_with('“') {
                                    // Actions go to the small pill under the orb; anything else
                                    // (a question, "the site wants a human check") to the panel.
                                    let mut sh = shared.lock().unwrap();
                                    if st == "working" && action_word(cap).is_some() {
                                        sh.activity = cap.to_string();
                                        // Working again ("Thinking", "Pressing down"): the last
                                        // answer is stale; it showed under "Thinking" (12-19).
                                        sh.caption = String::new();
                                        sh.card = false;
                                    } else if st == "working" || st == "done" {
                                        sh.caption = cap.to_string();
                                        sh.caption_at = Instant::now();
                                        sh.card = false;
                                        if st == "done" { sh.activity = String::new(); }
                                    }
                                    drop(sh);
                                    post();
                                }
                            }
                        }
                    } else if line.starts_with("[hearing]") {
                        // The mic heard you start talking: the last answer goes at once, not
                        // when the transcript lands ~2 s later (12-19).
                        let mut sh = shared.lock().unwrap();
                        sh.caption = String::new();
                        sh.card = false;
                        sh.question.clear();
                        sh.choices.clear();
                        sh.transcript = String::new();
                        drop(sh);
                        post();
                    } else if line.starts_with("[you] ") {
                        new_reply = true;              // only its latest reply is shown
                        // A new request: the previous spoken answer must not remain on screen.
                        let mut sh = shared.lock().unwrap();
                        sh.caption = String::new();
                        sh.card = false;
                        sh.question.clear();
                        sh.choices.clear();
                        sh.activity = String::new();
                        sh.transcript.clear();
                        sh.transcript_at = Instant::now();
                        drop(sh);
                        post();
                    } else if line.starts_with("[nyx] ") {
                        let said = line.strip_prefix("[nyx] ").unwrap_or("").trim();
                        let mut sh = shared.lock().unwrap();
                        if new_reply || sh.transcript.is_empty() {
                            sh.transcript = said.to_string();
                            sh.transcript_at = Instant::now();
                            new_reply = false;
                        } else {
                            let before = sh.transcript.chars().count() as f32;
                            sh.transcript.push(' ');
                            sh.transcript.push_str(said);
                            sh.transcript_at = Instant::now() - Duration::from_secs_f32(before / 165.0);
                        }
                        drop(sh);
                        post();
                    } else if line.starts_with('{') && line.contains("\"status\"") {
                        if let Ok(v) = serde_json::from_str::<serde_json::Value>(&line) {
                            if let Some(s) = v.get("status").and_then(|x| x.as_str()) {
                                status = s.to_string();
                            }
                            if let Some(a) = v.get("answer").and_then(|x| x.as_str()) {
                                answer = a.to_string();
                            }
                        }
                    }
                }
            }

            {
                let mut sh = shared.lock().unwrap();
                if let Some(mut ch) = sh.proc.take() {
                    let _ = ch.wait();
                }
                sh.voice_on = false;
                sh.question.clear();
                sh.choices.clear();
                sh.transcript.clear();
                sh.transcript_at = Instant::now();
                if sh.state != HudState::Stopped {
                    // Finished: return to the prompt; a timeout must not leave the old voice
                    // transcript looking live after the microphone process has exited.
                    sh.state = HudState::Idle;
                    if voice && status == "timeout" && answer.is_empty() {
                        sh.card = false;
                        sh.caption = "Voice session ended · tap the mic to start again".to_string();
                    } else {
                        sh.card = !answer.is_empty();
                        sh.caption = answer;
                    }
                    sh.activity = String::new();
                    sh.caption_at = Instant::now();
                }
            }
            post();
            std::thread::sleep(Duration::from_millis(2000));
            {
                let mut sh = shared.lock().unwrap();
                if sh.proc.is_none() && !sh.voice_on {
                    sh.state = HudState::Idle;
                }
            }
            post();
        });
    }

    fn on_char(&mut self, ch: u32) {
        if !self.editing {
            return;
        }
        match ch {
            13 => self.submit(),
            27 => {
                if self.settings.is_some() {
                    self.settings = None;
                } else {
                    self.dismiss();
                }
            }
            8 => {
                self.input.pop();
            }
            22 => {
                if let Some(clip) = read_clipboard_text() {
                    self.input.push_str(&clip);
                }
            }
            c if c >= 32 => {
                if let Some(chr) = char::from_u32(c) {
                    self.input.push(chr);
                }
            }
            _ => {}
        }
    }

    fn render(&mut self) {
        if !self.visible {
            return;
        }
        // Refresh refracted desktop backdrop ~4x/sec while visible
        if self.last_back.elapsed() >= Duration::from_millis(250) {
            self.grab_backdrop();
            self.last_back = Instant::now();
        }

        let (state, voice_on, caption, caption_at, activity, transcript, transcript_at, is_card, question, choices) = {
            let sh = self.shared.lock().unwrap();
            (sh.state, sh.voice_on, sh.caption.clone(), sh.caption_at, sh.activity.clone(),
             sh.transcript.clone(), sh.transcript_at, sh.card, sh.question.clone(), sh.choices.clone())
        };
        let act_word = action_word(&activity);

        let running = (state == HudState::Working || voice_on) && !film();
        if running != self.hidden_from_capture {
            self.hidden_from_capture = running;
            unsafe {
                let _ = SetWindowDisplayAffinity(self.hwnd, if running { WDA_EXCLUDEFROMCAPTURE } else { WDA_NONE });
            }
        }
        let scale = self.dpi / 96.0;
        let now = Instant::now();
        let dt = now.duration_since(self.last_frame).as_secs_f32();
        self.last_frame = now;
        let t = self.t0.elapsed().as_secs_f32();
        if self.orb_pulse_at.map(|at| at.elapsed().as_secs_f32() > 0.85).unwrap_or(false) {
            self.orb_pulse_at = None;
        }
        // Nocturne morph forms (gpu.rs Form order) for what the agent is doing.
        // The particles morph with what it is doing right now.
        // 12-18: the idle swirl is the one he likes; thinking, waiting, checking and finding use it.
        // The 12-18 extra forms (17-23, still in hud.hlsl) are not used: they did not look good.
        let act_form: Option<u8> = act_word.map(|w| match w {
            "Typing" | "Pressing" => 3,
            "Opening" | "Going" | "Switching" => 5,
            "Clicking" | "Double-clicking" | "Right-clicking" | "Dragging" | "Pointing" | "Holding" => 2,
            "Looking" | "Turning" | "Watching" | "Reading" => 1,
            _ => 0,                          // thinking, scrolling, waiting, checking, finding
        });
        let want: u8 = match (state, act_form) {
            (HudState::Working, Some(f)) => f,
            _ if voice_on => 13,
            (HudState::Idle, _) => 0,
            (HudState::Done, _) => 8,
            (HudState::Stopped, _) => 11,
            (HudState::Working, None) => 0,
        };
        if want != self.form.1 {
            self.form = (self.form.1, want, now);
        }
        let morph_k = (now.duration_since(self.form.2).as_secs_f32() / 0.66).clamp(0.0, 1.0);
        // Nocturne hue(): Check green, Error red, everything else COOL.
        let form_tint = match want {
            8 | 12 => [0.6, 0.871, 0.714, 1.0],
            11 => [0.945, 0.608, 0.596, 1.0],
            9 => [0.592, 0.6, 0.643, 1.0],
            _ => [0.694, 0.8, 1.0, 1.0],
        };
        let w_dip = WIN_W as f32;
        let pill_x = (w_dip - PILL_W) * 0.5;
        let text_left = pill_x + 20.0;
        let right_reserve = 200.0;
        let input_max_w = PILL_W - 20.0 - right_reserve;

        // Measure wrapped input height for downward expansion (masked as dots when entering an API key)
        let shown_input: String = if self.editing_key.is_some() {
            "\u{2022}".repeat(self.input.chars().count().min(36))
        } else {
            self.input.clone()
        };
        let text_entry = (state == HudState::Idle && !voice_on)
            || (voice_on && self.editing) || (state == HudState::Working && self.editing);
        let input_layout = if text_entry && !shown_input.is_empty() {
            self.gfx.layout_text(&shown_input, &self.gfx.fonts.input, input_max_w, 96.0).ok()
        } else {
            None
        };
        let pill_h = if question.is_empty() {
            match &input_layout {
                Some((_, _, h)) if *h > 24.0 => (h + 24.0).clamp(PILL_MIN_H, 118.0),
                _ => PILL_MIN_H,
            }
        } else {
            106.0
        };
        self.pill_rect = Rect::new(pill_x, PILL_Y, PILL_W, pill_h);
        self.choice_rects.clear();
        if !question.is_empty() && choices.len() >= 2 {
            let left = pill_x + 12.0;
            let gap = 7.0;
            let total_w = PILL_W - 24.0;
            let bw = (total_w - gap * (choices.len().saturating_sub(1) as f32))
                / choices.len() as f32;
            for (i, label) in choices.iter().take(4).enumerate() {
                self.choice_rects.push((
                    Rect::new(left + i as f32 * (bw + gap), PILL_Y + 70.0, bw, 27.0),
                    label.clone(),
                ));
            }
        }
        self.orb_rect = Rect::new(w_dip * 0.5 - self.orb_radius - 8.0, ORB_CY - self.orb_radius - 8.0, (self.orb_radius + 8.0) * 2.0, (self.orb_radius + 8.0) * 2.0);
        self.skin_prev_rect = Rect::new(w_dip * 0.5 - self.orb_radius - 20.0, ORB_CY - 7.0, 14.0, 14.0);
        self.skin_next_rect = Rect::new(w_dip * 0.5 + self.orb_radius + 6.0, ORB_CY - 7.0, 14.0, 14.0);
        self.lock_rect = Rect::new(w_dip * 0.5 + self.orb_radius * 0.42, ORB_CY + self.orb_radius * 0.42, 16.0, 16.0);
        self.resize_rect = Rect::new(w_dip * 0.5 + self.orb_radius + 8.0, ORB_CY + self.orb_radius + 1.0, 18.0, 18.0);

        let btn_cy = PILL_Y + PILL_MIN_H * 0.5;
        let mic_cx = pill_x + PILL_W - 24.0;
        self.mic_rect = Rect::new(mic_cx - 16.0, btn_cy - 16.0, 32.0, 32.0);
        let spk_cx = mic_cx - 36.0;
        self.spk_rect = Rect::new(spk_cx - 15.0, btn_cy - 15.0, 30.0, 30.0);
        let settings_cx = spk_cx - 36.0;
        self.settings_rect = Rect::new(settings_cx - 15.0, btn_cy - 15.0, 30.0, 30.0);
        if state == HudState::Working || voice_on {
            let sb_cx = mic_cx - 108.0;
            self.stop_rect = Rect::new(sb_cx - 15.0, btn_cy - 15.0, 30.0, 30.0);
        } else {
            self.stop_rect = Rect::default();
        }
        self.input_rect = if (state == HudState::Idle && !voice_on) || voice_on
            || state == HudState::Working {
            Rect::new(pill_x, PILL_Y, PILL_W - 200.0, pill_h)
        } else { Rect::default() };

        // Measure downward-expanding caption box
        let mut cap_layout = None;
        // Answer card: (headline, detail, key fact, fact pill width, headline height, detail alpha)
        let mut card: Option<(Option<windows::Win32::Graphics::DirectWrite::IDWriteTextLayout>,
                              Option<windows::Win32::Graphics::DirectWrite::IDWriteTextLayout>,
                              Option<String>, f32, f32, f32)> = None;
        self.copy_rect = Rect::default();
        let cap_y = PILL_Y + pill_h + 10.0;
        let caption = if self.settings.is_some() { String::new() } else { caption };
        self.settings_rows.clear();
        let mut settings_heads: Vec<(f32, &'static str)> = Vec::new();
        let mut settings_vals: Vec<(f32, String, String, bool)> = Vec::new();
        let brain_now = self.brain.clone();
        let mcp_now = self.mcp_plugins.lock().map(|v| v.clone()).unwrap_or_default();
        let perms_now = self.perms.clone();
        let key_saved_now = self.key_saved;
        let editing_key_now = self.editing_key;
        let scroll_now = self.settings_scroll;
        if let Some((_, _, mic, sp, vo, skin)) = &self.settings {
            let mut all_rows: Vec<(u8, String, String, bool)> = vec![
                (0u8, "Microphone".into(), if mic.is_empty() { "Windows default".into() } else { mic.clone() }, false),
                (1u8, "Speaker".into(), if sp.is_empty() { "Windows default".into() } else { sp.clone() }, false),
                (2u8, "Voice".into(), if vo.is_empty() { "Default voice".into() } else { vo.clone() }, false),
                (6u8, "Voice AI".into(), if self.voice_provider.is_empty() { "Gemini Live".into() } else { self.voice_provider.clone() }, false),
                (3u8, "Brain".into(), if brain_now.is_empty() { "Gemini Live".into() } else { brain_now.clone() }, false),
                (4u8, "Permissions".into(), if perms_now.is_empty() { "Ask".into() } else { perms_now.clone() }, false),
                (5u8, "Orb skin".into(), skin.clone(), false),
                (7u8, "Panel background".into(), self.bg_style.clone(), false),
                (8u8, "Repeat after success".into(), if self.repeat_enabled { "On" } else { "Off" }.into(), false),
                (9u8, "Multi-task windows".into(), if self.multi_window { "On" } else { "Off" }.into(), false),
                (10u8, "Autonomy".into(), if self.allow_user_clicks { "On" } else { "Off" }.into(), false),
                (11u8, "Wake name mode".into(), if self.wake_word { "On" } else { "Off" }.into(), false),
                (12u8, "No API mode".into(), self.no_api_mode.clone(), false),
                (13u8, "Playground".into(), self.no_api_site.clone(), false),
                (14u8, "Mouse speed".into(), self.mouse_speed.clone(), false),
            ];
            for (ki, (label, _, _)) in KEY_SLOTS.iter().enumerate() {
                let status = if editing_key_now == Some(ki) {
                    "Type or paste above, press Enter…".to_string()
                } else if key_saved_now[ki] {
                    "Saved  \u{00B7}  click to update".to_string()
                } else {
                    "Not set  \u{00B7}  click to add".to_string()
                };
                all_rows.push((20u8 + ki as u8, label.to_string(), status, true));
            }
            // MCP plugins (lazy catalog): click downloads, then enables, then disables.
            for (i, (_pid, label, status, dangerous)) in mcp_now.iter().enumerate() {
                let shown = match status.as_str() {
                    "active" => "Active  \u{00B7}  click to disable".to_string(),
                    "installed_disabled" => "Installed  \u{00B7}  off  \u{00B7}  click to enable".to_string(),
                    "installing" => "Downloading\u{2026}".to_string(),
                    _ => "Click to download".to_string(),
                };
                let head = if *dangerous { format!("{label} !") } else { label.clone() };
                all_rows.push((30u8 + i as u8, head, shown, true));
            }
            let max_vis = 5usize;
            let start = scroll_now.min(all_rows.len().saturating_sub(max_vis));
            let mut y = cap_y + 14.0;
            for (kind, head, shown, is_key) in all_rows.into_iter().skip(start).take(max_vis) {
                let row = Rect::new(pill_x + 12.0, y, PILL_W - 24.0, 40.0);
                if is_key {
                    self.settings_rows.push((Rect::new(row.x + 150.0, y, row.w - 150.0, 40.0), kind, String::new()));
                } else {
                    self.settings_rows.push((Rect::new(row.x + row.w - 44.0, y, 44.0, 40.0), kind, String::new()));
                    self.settings_rows.push((Rect::new(row.x + 150.0, y, 44.0, 40.0), kind, "<".into()));
                    self.settings_rows.push((Rect::new(row.x + 194.0, y, row.w - 238.0, 40.0), kind, String::new()));
                }
                settings_vals.push((y, head, shown, is_key));
                let _ = settings_heads.len();
                y += 46.0;
            }
            y += 6.0;
            let h = (y - cap_y + 24.0).min(WIN_H as f32 - cap_y - 8.0);
            self.cap_h = h;
            self.cap_rect = Rect::new(pill_x, cap_y, PILL_W, h);
        } else if (state == HudState::Done || is_card) && !caption.is_empty() && caption != "Done" {
            let (head, detail) = split_answer(&caption);
            let fact = key_fact(&head);
            let typed = head.clone();
            let fact_w = fact.as_ref().map(|f| (f.chars().count() as f32 * 8.6 + 30.0).min(170.0)).unwrap_or(0.0);
            let hw = PILL_W - 40.0 - if fact_w > 0.0 { fact_w + 14.0 } else { 0.0 };
            let max_cap_h = (WIN_H as f32 - cap_y - 16.0).max(60.0);
            let hl = self.gfx.layout_text(&typed, &self.gfx.fonts.headline, hw, 96.0).ok().map(|x| x.0);
            let head_h = self.gfx.layout_text(&head, &self.gfx.fonts.headline, hw, 96.0).map(|x| x.2).unwrap_or(24.0).max(24.0);
            let dl = if detail.is_empty() { None } else {
                self.gfx.layout_text(&detail, &self.gfx.fonts.caption, PILL_W - 40.0, 120.0).ok() };
            let dh = dl.as_ref().map(|x| x.2 + 8.0).unwrap_or(0.0);
            let target_h = (16.0 + head_h + dh + 18.0).clamp(56.0, max_cap_h);
            if self.cap_h < 1.0 {
                self.cap_h = target_h;
            } else {
                self.cap_h += (target_h - self.cap_h) * 0.35;
                if (self.cap_h - target_h).abs() < 0.6 { self.cap_h = target_h; }
            }
            self.cap_rect = Rect::new(pill_x, cap_y, PILL_W, self.cap_h);
            let since = caption_at.elapsed().as_secs_f32();
            let detail_a = ((since - 0.12) / 0.3).clamp(0.0, 1.0);
            card = Some((hl, dl.map(|x| x.0), fact, fact_w, head_h, detail_a));
        } else if {
            // Voice transcript: shown in this same reply panel as the others, not a separate
            // floating box under it. Only the latest few lines; fades once it stops talking.
            let total = transcript.chars().count() as f32;
            let idle_s = transcript_at.elapsed().as_secs_f32() - total / 165.0;
            !transcript.is_empty() && idle_s < 8.0
        } {
            let n = ((transcript_at.elapsed().as_secs_f32() * 165.0) as usize + 1).min(transcript.chars().count());
            let typed: Vec<char> = transcript.chars().take(n).collect();
            let start = typed.len().saturating_sub(220);
            let mut shown: String = typed[start..].iter().collect();
            if start > 0 {
                if let Some(sp) = shown.find(' ') { shown = format!("\u{2026}{}", &shown[sp + 1..]); }
            }
            let max_cap_h = (WIN_H as f32 - cap_y - 16.0).max(40.0);
            if let Ok((lay, _, h)) = self.gfx.layout_text(&shown, &self.gfx.fonts.caption, PILL_W - 36.0, max_cap_h - 22.0) {
                let target_h = (h + 24.0).clamp(42.0, max_cap_h);
                if self.cap_h < 1.0 {
                    self.cap_h = target_h;
                } else {
                    self.cap_h += (target_h - self.cap_h) * 0.35;
                    if (self.cap_h - target_h).abs() < 0.6 {
                        self.cap_h = target_h;
                    }
                }
                self.cap_rect = Rect::new(pill_x, cap_y, PILL_W, self.cap_h);
                cap_layout = Some(lay);
            }
        } else if !caption.is_empty() {
            let n_chars = ((caption_at.elapsed().as_secs_f32() * 165.0) as usize + 1).min(caption.chars().count());
            let visible_cap: String = caption.chars().take(n_chars).collect();
            let max_cap_h = (WIN_H as f32 - cap_y - 16.0).max(40.0);
            if let Ok((lay, _, h)) = self.gfx.layout_text(&visible_cap, &self.gfx.fonts.caption, PILL_W - 36.0, max_cap_h - 22.0) {
                let target_h = (h + 24.0).clamp(42.0, max_cap_h);
                if self.cap_h < 1.0 {
                    self.cap_h = target_h;
                } else {
                    self.cap_h += (target_h - self.cap_h) * 0.35;
                    if (self.cap_h - target_h).abs() < 0.6 {
                        self.cap_h = target_h;
                    }
                }
                self.cap_rect = Rect::new(pill_x, cap_y, PILL_W, self.cap_h);
                cap_layout = Some(lay);
            }
        } else {
            // Minimizing back to the "Ask Nyx." prompt: ease the panel closed instead of snapping.
            if self.cap_h > 0.5 {
                let k = (1.0 - (-dt * 14.0).exp()).clamp(0.05, 1.0);
                self.cap_h += (0.0 - self.cap_h) * k;
                if self.cap_h < 0.5 {
                    self.cap_h = 0.0;
                }
            } else {
                self.cap_h = 0.0;
            }
            if self.cap_h > 0.0 {
                self.cap_rect = Rect::new(pill_x, cap_y, PILL_W, self.cap_h);
            } else {
                self.cap_rect = Rect::default();
            }
        }
        // Visible frame (orb + pill + open panel): WM_NCHITTEST puts the resize band on
        // its edges and its 18 DIP corner grips on its corners — never on the window box.
        let (mut fx0, mut fy0) = (self.pill_rect.x.min(self.orb_rect.x), self.pill_rect.y.min(self.orb_rect.y));
        let (mut fx1, mut fy1) = ((self.pill_rect.x + self.pill_rect.w).max(self.orb_rect.x + self.orb_rect.w),
                                  (self.pill_rect.y + self.pill_rect.h).max(self.orb_rect.y + self.orb_rect.h));
        if self.cap_rect.h > 0.0 {
            fx0 = fx0.min(self.cap_rect.x);
            fy0 = fy0.min(self.cap_rect.y);
            fx1 = fx1.max(self.cap_rect.x + self.cap_rect.w);
            fy1 = fy1.max(self.cap_rect.y + self.cap_rect.h);
        }
        self.frame_rect = Rect::new(fx0, fy0, fx1 - fx0, fy1 - fy0);
        let grip = 9.0; // half of the 18 DIP corner grip, centred on the frame corner
        self.resize_corners = [
            Rect::new(fx0 - grip, fy0 - grip, 18.0, 18.0), // top-left
            Rect::new(fx1 - grip, fy0 - grip, 18.0, 18.0), // top-right
            Rect::new(fx0 - grip, fy1 - grip, 18.0, 18.0), // bottom-left
            Rect::new(fx1 - grip, fy1 - grip, 18.0, 18.0), // bottom-right
        ];
        let settings_rows = self.settings_rows.clone();
        let settings_cur = self.settings.as_ref().map(|s| (s.2.clone(), s.3.clone(), s.4.clone(), s.5.clone()));
        let cap_bottom = self.cap_rect.y + self.cap_rect.h;

        // What it is doing: a small pill under the orb ("Clicking…").
        let act_label = act_word.filter(|_| state == HudState::Working)
            .map(|w| format!("{w}\u{2026}"));
        let work_label: String = if state == HudState::Working && self.editing {
            "TYPE A CHANGE · ENTER SENDS".to_string()
        } else {
            act_label.clone().unwrap_or_else(|| "Working\u{2026}".to_string())
        };
        let voice_label: String = act_label.clone().unwrap_or_else(|| "LIVE · talk or click field to type · Enter sends".to_string());

        // Nocturne liquid-glass orb palettes
        let (acc_a, acc_b, orb_mode) = if voice_on {
            ([0.96, 0.25, 0.42, 1.0], [0.75, 0.45, 1.0, 0.5 + 0.5 * (t * 4.5).sin()], 2.0)
        } else {
            match state {
                HudState::Working => ([0.14, 0.78, 0.88, 1.0], [0.46, 0.58, 1.0, 0.5 + 0.5 * (t * 3.8).sin()], 1.0),
                HudState::Done => ([0.20, 0.83, 0.60, 1.0], [0.58, 0.94, 0.82, 0.35], 3.0),
                HudState::Stopped => ([0.98, 0.57, 0.24, 1.0], [0.99, 0.78, 0.48, 0.25], 4.0),
                HudState::Idle => ([0.38, 0.46, 0.98, 1.0], [0.71, 0.55, 1.0, 0.25 + 0.15 * (t * 1.8).sin()], 0.0),
            }
        };

        // The panel plate is off by default (bg_style "None"): the shader gets an empty
        // pill box, so only the orb, text and controls are drawn on the transparent surface.
        let panel_on = self.panel_backdrop_enabled();
        let pill_param = if panel_on {
            [pill_x * scale, PILL_Y * scale, PILL_W * scale,
             (pill_h + if self.cap_h > 0.0 { 10.0 * (self.cap_h / 12.0).min(1.0) + self.cap_h } else { 0.0 }) * scale]
        } else {
            [0.0, 0.0, 0.0, 0.0]
        };
        let params = HudParams {
            size: [0.0, 0.0],
            scale,
            time: t,
            orb: [w_dip * 0.5 * scale, ORB_CY * scale, self.orb_radius * scale, orb_mode],
            // One glass panel: when there is a reply or settings, the bar grows down to hold it.
            pill: pill_param,
            cap: [0.0, 0.0, 0.0, 0.0],
            accent_a: acc_a,
            accent_b: { let _ = acc_b; form_tint },
            back_info: [0.0, 0.0, 0.0, 1.0],
            form: [self.form.0 as f32, self.form.1 as f32, morph_k,
                   self.orb_pulse_at.map(|at| (1.0 - at.elapsed().as_secs_f32() / 0.85).clamp(0.0, 1.0)).unwrap_or(0.0)],
            aux: [if running { 1.0 } else { 0.0 }, if card.is_some() { 1.0 } else { 0.0 },
                  orb_skin_id(&self.orb_skin), match self.bg_style.as_str() { "Glass" => 1.0, "Crystal" => 2.0, "None" => 3.0, _ => 0.0 }],
        };
        let copied = self.copied_at.map(|c| c.elapsed().as_secs_f32() < 1.6).unwrap_or(false);
        let copy_rect = self.copy_rect;

        let editing = self.editing;
        // Smooth typing: the caret glides to the end of the text and new letters are
        // revealed behind it instead of popping in.
        // Where the text really ends (the last line of a wrapped prompt, not its widest line).
        let caret_pos: Option<(f32, f32, f32)> = input_layout.as_ref().and_then(|(lay, _, _)| {
            let n = self.input.encode_utf16().count() as u32;
            if n == 0 { return None; }
            let (mut x, mut y) = (0f32, 0f32);
            let mut m = windows::Win32::Graphics::DirectWrite::DWRITE_HIT_TEST_METRICS::default();
            unsafe { lay.HitTestTextPosition(n - 1, true.into(), &mut x, &mut y, &mut m).ok()?; }
            Some((x, y, m.height))
        });
        let caret_target = match (&input_layout, caret_pos) {
            (Some(_), Some((x, _, _))) => text_left + x,
            (Some((_, lw, _)), None) => text_left + lw,
            (None, _) => text_left,
        };
        if caret_target < 0.0 || self.caret_x < 0.0 || caret_target < self.caret_x - 40.0 {
            self.caret_x = caret_target;
        } else {
            self.caret_x += (caret_target - self.caret_x) * (dt * 24.0).min(1.0);
        }
        let caret_x = self.caret_x;
        let gliding = (caret_target - caret_x).abs() > 0.6;
        let caret_a = if gliding { 1.0 } else { 0.55 + 0.45 * (t * 3.4).cos().max(-1.0) };
        let mic_rect = self.mic_rect;
        let stop_rect = self.stop_rect;
        let cap_rect = self.cap_rect;

        let choice_rects = self.choice_rects.clone();
        // Update the typewriter state before borrowing self.gfx for the draw closure.
        let idle_hint = if input_layout.is_none() && state == HudState::Idle && !voice_on
            && !editing && editing_key_now.is_none() {
            Some(self.idle_hint_text())
        } else {
            None
        };
        let _ = self.gfx.frame(params, self.dpi, |g| {

            if !question.is_empty() {
                g.draw_text("NEEDS YOUR INPUT", &g.fonts.status,
                    Rect::new(text_left, PILL_Y + 4.0, PILL_W - 190.0, 18.0),
                    Color::rgba(0.69, 0.80, 1.0, 0.92));
                g.draw_text(&question, &g.fonts.caption,
                    Rect::new(text_left, PILL_Y + 25.0, PILL_W - 190.0, 34.0),
                    Color::rgba(0.96, 0.97, 1.0, 0.98));
                for (rect, label) in &choice_rects {
                    g.fill_round(*rect, 13.0, Color::rgba(0.69, 0.80, 1.0, 0.18));
                    g.stroke_round(*rect, 13.0, 1.0, Color::rgba(0.69, 0.80, 1.0, 0.44));
                    let short_label: String = label.chars().take(12).collect();
                    g.draw_text(&short_label, &g.fonts.caption, *rect,
                        Color::rgba(0.96, 0.97, 1.0, 1.0));
                }
            }

            // Top bar text / input
            if (state == HudState::Idle && !voice_on) || (voice_on && editing)
                || state == HudState::Working {
                if let Some((ref lay, lw, lh)) = input_layout {
                    let ty = if lh > 24.0 { PILL_Y + 12.0 } else { PILL_Y + (PILL_MIN_H - lh) * 0.5 };
                    let full = Color::rgba(0.96, 0.97, 1.0, 0.98);
                    if lh <= 24.0 && caret_x >= 0.0 {
                        let split = caret_x + 1.0;
                        g.draw_layout_clipped(lay, text_left, ty, full, Rect::new(text_left - 4.0, ty - 4.0, split - text_left + 4.0, lh + 8.0));
                        g.draw_layout_clipped(lay, text_left, ty, Color::rgba(0.96, 0.97, 1.0, 0.28), Rect::new(split, ty - 4.0, lw + 8.0, lh + 8.0));
                    } else {
                        g.draw_layout(lay, text_left, ty, full);
                    }
                    if editing {
                        let cx = if caret_x >= 0.0 { caret_x + 2.0 } else { text_left + lw + 2.0 };
                        let cx = cx.min(text_left + input_max_w);
                        let cy = match caret_pos {
                            Some((_, y, h)) => ty + y + ((h - 17.0) * 0.5).max(0.0),
                            None => ty + (lh - 16.0).max(0.0),
                        };
                        g.fill_round(Rect::new(cx, cy, 2.0, 17.0), 1.0, Color::rgba(0.69, 0.80, 1.0, caret_a));
                    }
                } else {
                    let hint_owned: String;
                    let hint = if let Some(ki) = editing_key_now {
                        hint_owned = format!("Paste {} and press Enter (empty clears)…", KEY_SLOTS[ki].0);
                        hint_owned.as_str()
                    } else if state == HudState::Working && editing {
                        "Type a change and press Enter to steer…"
                    } else if state == HudState::Working {
                        "Click to steer · type a change while Nyx works…"
                    } else if editing && voice_on {
                        "Type a message and press Enter to speak live…"
                    } else if editing {
                        "Type a task and press Enter…"
                    } else {
                        hint_owned = idle_hint.as_deref().unwrap_or("Ask Nyx…").to_string();
                        hint_owned.as_str()
                    };
                    g.draw_text(
                        hint,
                        &g.fonts.status,
                        Rect::new(text_left, PILL_Y, input_max_w, PILL_MIN_H),
                        Color::rgba(0.96, 0.96, 0.97, 0.50),
                    );
                    if editing {
                        g.fill_round(Rect::new(text_left - 2.0, PILL_Y + 14.0, 2.0, 18.0), 1.0, Color::rgba(0.69, 0.80, 1.0, caret_a));
                    }
                }
            } else {
                // What it is doing right now ("Clicking…"), in the main bar.
                let (lbl, col) = if voice_on {
                    (voice_label.as_str(), Color::rgba(0.86, 0.89, 0.96, 0.98))
                } else {
                    match state {
                        HudState::Working => (work_label.as_str(), Color::rgba(0.694, 0.80, 1.0, 0.98)),
                        HudState::Done => ("Done", Color::rgba(0.52, 0.95, 0.76, 0.98)),
                        _ => ("Stopped", Color::rgba(1.0, 0.78, 0.52, 0.98)),
                    }
                };
                // Centred, with the same light sweep the glass gets (hud.hlsl activeFx).
                if let Ok((lay, _, _)) = g.layout_text(lbl, &g.fonts.center, PILL_W, PILL_MIN_H) {
                    if running {
                        // A slow, smooth breathe (clipped bright bands cut through the glyphs and
                        // looked glitchy, 12-18). The light sweep stays on the glass.
                        let k = 0.80 + 0.20 * (0.5 + 0.5 * (t * 2.2).sin());
                        g.draw_layout(&lay, pill_x, PILL_Y, Color::rgba(col.r, col.g, col.b, col.a * k));
                    } else {
                        g.draw_layout(&lay, pill_x, PILL_Y, col);
                    }
                }
            }

            // Subtle skin carousel arrows flank the orb; click to cycle without opening settings.
            for (r, glyph) in [(self.skin_prev_rect, "\u{E76B}"), (self.skin_next_rect, "\u{E76C}")] {
                let cx = r.x + r.w * 0.5;
                let cy = r.y + r.h * 0.5;
                g.fill_ellipse(cx, cy, 6.0, 6.0, Color::rgba(1.0, 1.0, 1.0, 0.025));
                g.draw_text(glyph, &g.fonts.icon, r, Color::rgba(0.82, 0.86, 0.96, 0.48));
            }
            // Current skin name makes the carousel discoverable.
            g.draw_text(&self.orb_skin, &g.fonts.small,
                Rect::new(w_dip * 0.5 - 50.0, ORB_CY + self.orb_radius + 7.0, 100.0, 16.0),
                Color::rgba(0.78, 0.82, 0.92, 0.55));

            // Small, intentionally low-contrast lock control sits on the orb itself.
            let lock_glyph = if self.locked { "\u{E72E}" } else { "\u{E785}" };
            g.fill_ellipse(self.lock_rect.x + 8.0, self.lock_rect.y + 8.0, 9.0, 9.0, Color::rgba(0.02, 0.03, 0.06, 0.28));
            g.draw_text(lock_glyph, &g.fonts.icon, self.lock_rect, Color::rgba(0.90, 0.93, 1.0, 0.38));
            if !self.locked {
                g.draw_text("\u{E8A7}", &g.fonts.icon, self.resize_rect, Color::rgba(0.86, 0.90, 1.0, 0.42));
            }
            // Settings replaces the always-visible repeat toggle.
            g.fill_ellipse(self.settings_rect.x + 15.0, self.settings_rect.y + 15.0, 12.0, 12.0,
                           Color::rgba(1.0, 1.0, 1.0, 0.045));
            g.draw_text("\u{E713}", &g.fonts.icon, self.settings_rect,
                        Color::rgba(0.82, 0.87, 0.96, 0.72));

            // Mic button
            let mcx = mic_rect.x + mic_rect.w * 0.5;
            let mcy = mic_rect.y + mic_rect.h * 0.5;
            if voice_on {
                let pulse = 0.5 + 0.5 * (t * 4.8).sin();
                g.fill_ellipse(mcx, mcy, 17.5, 17.5, Color::rgba(0.96, 0.25, 0.42, 0.22 + 0.20 * pulse));
                g.fill_ellipse(mcx, mcy, 14.5, 14.5, Color::rgba(0.90, 0.14, 0.34, 0.95));
                g.draw_text("\u{E720}", &g.fonts.icon, mic_rect, Color::rgba(1.0, 1.0, 1.0, 1.0));
            } else {
                g.fill_ellipse(mcx, mcy, 14.5, 14.5, Color::rgba(1.0, 1.0, 1.0, 0.08));
                g.stroke_ellipse(mcx, mcy, 14.5, 14.5, 1.0, Color::rgba(1.0, 1.0, 1.0, 0.18));
                g.draw_text("\u{F781}", &g.fonts.icon, mic_rect, Color::rgba(0.80, 0.84, 0.92, 0.90));
            }

            // Speaker button: voice replies on, or silent (text only, with a slash)
            {
                let r = self.spk_rect;
                let cx = r.x + r.w * 0.5;
                let cy = r.y + r.h * 0.5;
                g.fill_ellipse(cx, cy, 13.5, 13.5, Color::rgba(1.0, 1.0, 1.0, 0.08));
                g.stroke_ellipse(cx, cy, 13.5, 13.5, 1.0, Color::rgba(1.0, 1.0, 1.0, 0.18));
                let (glyph, col) = if self.silent {
                    ("\u{E74F}", Color::rgba(1.0, 0.78, 0.52, 0.95))
                } else {
                    ("\u{E767}", Color::rgba(0.80, 0.84, 0.92, 0.90))
                };
                g.draw_text(glyph, &g.fonts.icon, r, col);
            }

            // Stop button
            if stop_rect.w > 1.0 {
                let scx = stop_rect.x + stop_rect.w * 0.5;
                let scy = stop_rect.y + stop_rect.h * 0.5;
                g.fill_ellipse(scx, scy, 13.5, 13.5, Color::rgba(1.0, 1.0, 1.0, 0.10));
                g.stroke_ellipse(scx, scy, 13.5, 13.5, 1.0, Color::rgba(1.0, 1.0, 1.0, 0.22));
                g.fill_round(Rect::new(scx - 4.5, scy - 4.5, 9.0, 9.0), 1.8, Color::rgba(0.98, 0.99, 1.0, 0.96));
            }

            if !self.locked {
                for r in self.resize_corners {
                    g.fill_round(r, 4.0, Color::rgba(1.0, 1.0, 1.0, 0.075));
                    g.stroke_round(r, 4.0, 1.0, Color::rgba(1.0, 1.0, 1.0, 0.20));
                }
            }

            // Hairline between the prompt and what is below it, inside the one panel.
            if cap_rect.h > 0.0 {
                g.fill_round(Rect::new(cap_rect.x + 18.0, cap_rect.y - 5.0, cap_rect.w - 36.0, 1.0), 0.5, Color::rgba(1.0, 1.0, 1.0, 0.08));
            }
            if settings_cur.is_some() {
                let n = settings_vals.len();
                let tint = [0.69f32, 0.80, 1.0];
                for (i, (y, head, shown, is_key)) in settings_vals.iter().enumerate() {
                    let row = Rect::new(cap_rect.x + 12.0, *y, cap_rect.w - 24.0, 40.0);
                    g.draw_text(head, &g.fonts.status, Rect::new(row.x + 10.0, row.y, 136.0, row.h),
                        Color::rgba(0.62, 0.65, 0.73, 1.0));
                    let pill = Rect::new(row.x + 150.0, row.y + 4.0, row.w - 150.0, 32.0);
                    g.fill_round(Rect::new(pill.x, pill.y + 2.0, pill.w, pill.h), 16.0, Color::rgba(0.0, 0.0, 0.0, 0.22));
                    g.fill_round(pill, 16.0, Color::rgba(1.0, 1.0, 1.0, 0.055));
                    g.stroke_round(pill, 16.0, 1.0, Color::rgba(1.0, 1.0, 1.0, 0.11));
                    if !*is_key {
                        for (cx, glyph) in [(pill.x + 17.0, "\u{E76B}"), (pill.x + pill.w - 17.0, "\u{E76C}")] {
                            g.fill_ellipse(cx, pill.y + pill.h * 0.5, 11.0, 11.0, Color::rgba(tint[0], tint[1], tint[2], 0.10));
                            g.stroke_ellipse(cx, pill.y + pill.h * 0.5, 11.0, 11.0, 1.0, Color::rgba(tint[0], tint[1], tint[2], 0.30));
                            g.draw_text(glyph, &g.fonts.icon, Rect::new(cx - 12.0, pill.y, 24.0, pill.h),
                                Color::rgba(tint[0], tint[1], tint[2], 0.95));
                        }
                        g.draw_text(shown, &g.fonts.center, Rect::new(pill.x + 32.0, pill.y, pill.w - 64.0, pill.h),
                            Color::rgba(0.95, 0.96, 1.0, 1.0));
                    } else {
                        let col = if shown.starts_with("Saved") {
                            Color::rgba(0.60, 0.87, 0.71, 1.0)
                        } else if shown.starts_with("Type") {
                            Color::rgba(tint[0], tint[1], tint[2], 1.0)
                        } else {
                            Color::rgba(0.65, 0.68, 0.76, 1.0)
                        };
                        g.draw_text(shown, &g.fonts.center, Rect::new(pill.x + 14.0, pill.y, pill.w - 28.0, pill.h), col);
                    }
                    if i + 1 < n {
                        g.fill_round(Rect::new(row.x + 10.0, row.y + 43.0, row.w - 20.0, 1.0), 0.5, Color::rgba(1.0, 1.0, 1.0, 0.045));
                    }
                }
                let foot = if scroll_now == 0 {
                    "Scroll down for MCP plugins, No API & API keys  \u{00B7}  Esc to close"
                } else {
                    "Scroll up for devices & Brain  \u{00B7}  Click a key to set/clear  \u{00B7}  Esc to close"
                };
                g.draw_text(foot, &g.fonts.small,
                    Rect::new(cap_rect.x + 20.0, cap_rect.y + cap_rect.h - 30.0, cap_rect.w - 40.0, 22.0), Color::rgba(0.52, 0.55, 0.62, 1.0));
            }
            // Answer card: headline, key fact pill, short detail, Copy.
            if let Some((ref hl, ref dl, ref fact, fact_w, head_h, detail_a)) = card {
                let x = cap_rect.x + 20.0;
                let y = cap_rect.y + 16.0;
                if let Some(l) = hl {
                    let a = (caption_at.elapsed().as_secs_f32() / 0.22).clamp(0.0, 1.0);
                    g.draw_layout(l, x, y, Color::rgba(0.95, 0.96, 0.99, a));
                }
                if let Some(f) = fact {
                    let pr = Rect::new(cap_rect.x + cap_rect.w - 20.0 - fact_w, y - 1.0, fact_w, 28.0);
                    g.fill_round(pr, 14.0, Color::rgba(0.694, 0.80, 1.0, 0.14));
                    g.stroke_round(pr, 14.0, 1.0, Color::rgba(0.694, 0.80, 1.0, 0.50));
                    g.fill_round(Rect::new(pr.x + 14.0, pr.y + 1.0, pr.w - 28.0, 1.0), 0.5, Color::rgba(1.0, 1.0, 1.0, 0.22));
                    g.draw_text(f, &g.fonts.center, pr,
                        Color::rgba(0.86, 0.91, 1.0, 1.0));
                }
                if let Some(l) = dl {
                    g.draw_layout(l, x, y + head_h + 8.0, Color::rgba(0.72, 0.76, 0.86, 0.92 * detail_a));
                }

            }
            // Downward-expanding caption text
            if let Some(ref lay) = cap_layout {
                g.draw_layout(lay, cap_rect.x + 18.0, cap_rect.y + 12.0, Color::rgba(0.94, 0.96, 1.0, 0.95));
            }
        });
    }
}

unsafe extern "system" fn wnd_proc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    let ptr = GetWindowLongPtrW(hwnd, GWLP_USERDATA) as *mut App;
    if ptr.is_null() {
        return DefWindowProcW(hwnd, msg, wparam, lparam);
    }
    let app = &mut *ptr;
    match msg {
        WM_MOUSEACTIVATE => LRESULT(MA_NOACTIVATE as isize),
        WM_SIZING => {
            let rect = &mut *(lparam.0 as *mut RECT);
            let width = (rect.right - rect.left).max(1);
            let height = (rect.bottom - rect.top).max(1);
            let ratio = WIN_W as f32 / WIN_H as f32;
            match wparam.0 as u32 {
                1 | 2 => { // left/right: keep the top edge fixed
                    let next_h = (width as f32 / ratio).round() as i32;
                    rect.bottom = rect.top + next_h;
                }
                3 | 6 => { // top/bottom: keep the left edge fixed
                    let next_w = (height as f32 * ratio).round() as i32;
                    rect.right = rect.left + next_w;
                }
                4 | 5 => { // top corners: keep the bottom edge fixed
                    let next_h = (width as f32 / ratio).round() as i32;
                    rect.top = rect.bottom - next_h;
                }
                7 | 8 => { // bottom corners: keep the top edge fixed
                    let next_h = (width as f32 / ratio).round() as i32;
                    rect.bottom = rect.top + next_h;
                }
                _ => {}
            }
            LRESULT(1)
        }
        WM_SIZE => {
            let width = (lparam.0 & 0xFFFF) as u32;
            let height = ((lparam.0 >> 16) & 0xFFFF) as u32;
            if width > 0 && height > 0 && wparam.0 != 1 {
                let base_w = WIN_W as f32 * app.base_dpi / 96.0;
                let base_h = WIN_H as f32 * app.base_dpi / 96.0;
                let sx = width as f32 / base_w.max(1.0);
                let sy = height as f32 / base_h.max(1.0);
                app.widget_scale = ((sx + sy) * 0.5).clamp(0.65, 1.60);
                app.dpi = app.base_dpi * app.widget_scale;
                let _ = app.gfx.resize(width, height);
                app.render();
            }
            LRESULT(0)
        }
        WM_EXITSIZEMOVE => {
            let mut r = RECT::default();
            if GetWindowRect(hwnd, &mut r).is_ok() {
                app.pos = (r.left, r.top);
                app.custom_pos = true;
            }
            app.persist_widget_settings();
            app.render();
            LRESULT(0)
        }
        WM_MOVE => {
            let mut r = RECT::default();
            if GetWindowRect(hwnd, &mut r).is_ok() {
                app.pos = (r.left, r.top);
                app.custom_pos = true;
            }
            LRESULT(0)
        }
        WM_NCHITTEST => {
            // Borderless window (WS_POPUP only, no thick frame, no caption style): all
            // move/resize zones come from here — edges/corners of the visible frame
            // resize, the orb and panel background are HTCAPTION drag surface, controls
            // stay HTCLIENT, and everything outside the drawn shapes is HTTRANSPARENT.
            let sx = (lparam.0 & 0xFFFF) as i16 as i32;
            let sy = ((lparam.0 >> 16) & 0xFFFF) as i16 as i32;
            let scale = app.dpi / 96.0;
            let x = (sx - app.pos.0) as f32 / scale;
            let y = (sy - app.pos.1) as f32 / scale;
            LRESULT(app.hit_test(x, y))
        }
        WM_SETCURSOR => {
            let mut pt = POINT::default();
            let _ = GetCursorPos(&mut pt);
            let scale = app.dpi / 96.0;
            let x = (pt.x - app.pos.0) as f32 / scale;
            let y = (pt.y - app.pos.1) as f32 / scale;
            // Mid-drag the cursor keeps the grabbed zone's shape even outside the frame.
            let hit = match app.drag_mode {
                3 => app.resize_hit,
                1 => HTCAPTION as isize,
                _ => app.hit_test(x, y),
            };
            let id = if hit == HTTOPLEFT as isize || hit == HTBOTTOMRIGHT as isize {
                IDC_SIZENWSE
            } else if hit == HTTOPRIGHT as isize || hit == HTBOTTOMLEFT as isize {
                IDC_SIZENESW
            } else if hit == HTLEFT as isize || hit == HTRIGHT as isize {
                IDC_SIZEWE
            } else if hit == HTTOP as isize || hit == HTBOTTOM as isize {
                IDC_SIZENS
            } else if hit == HTCAPTION as isize {
                IDC_SIZEALL
            } else if hit == HTCLIENT as isize && !app.locked && app.resize_rect.contains(x, y) {
                IDC_SIZENWSE
            } else if hit == HTCLIENT as isize && (app.mic_rect.contains(x, y) || app.stop_rect.contains(x, y) || app.spk_rect.contains(x, y)
                || app.copy_rect.contains(x, y) || app.skin_prev_rect.contains(x, y) || app.skin_next_rect.contains(x, y) || app.lock_rect.contains(x, y) || app.settings_rect.contains(x, y) || app.settings_rows.iter().any(|r| r.0.contains(x, y)) || app.choice_rects.iter().any(|r| r.0.contains(x, y))) {
                IDC_HAND
            } else if hit == HTCLIENT as isize && app.input_rect.contains(x, y) {
                IDC_IBEAM
            } else {
                IDC_ARROW
            };
            if let Ok(cur) = LoadCursorW(None, id) {
                SetCursor(Some(cur));
            }
            LRESULT(1)
        }
        WM_MOUSEMOVE if app.drag_mode != 0 => {
            let mut pt = POINT::default();
            let _ = GetCursorPos(&mut pt);
            if app.drag_mode == 1 {
                let nx = app.drag_origin.0 + pt.x - app.drag_start.0;
                let ny = app.drag_origin.1 + pt.y - app.drag_start.1;
                app.pos = (nx, ny);
                app.custom_pos = true;
                let _ = SetWindowPos(hwnd, Some(HWND_TOPMOST), nx, ny, 0, 0, SWP_NOSIZE | SWP_NOACTIVATE);
            } else if app.drag_mode == 2 {
                let delta = (pt.x - app.drag_start.0 + pt.y - app.drag_start.1) as f32 * 0.22;
                app.orb_radius = (app.drag_radius + delta).clamp(22.0, 72.0);
            } else if app.drag_mode == 3 {
                // Resize grip around the visible frame (not the window edge): grow/shrink
                // the whole widget on the grabbed axes, keep the 680x560 aspect (WM_SIZE
                // re-derives widget_scale/dpi from the new size), and anchor the opposite
                // edge — dragging HTLEFT keeps the right edge where it was, and so on.
                let (ox, oy, ow, oh) = app.resize_start_rect;
                let bw = WIN_W as f32 * app.base_dpi / 96.0;
                let bh = WIN_H as f32 * app.base_dpi / 96.0;
                let hit = app.resize_hit;
                let dx = (pt.x - app.drag_start.0) as f32;
                let dy = (pt.y - app.drag_start.1) as f32;
                let (mut ds, mut axes) = (0.0f32, 0.0f32);
                if hit == HTRIGHT as isize || hit == HTTOPRIGHT as isize || hit == HTBOTTOMRIGHT as isize {
                    ds += dx / bw.max(1.0); axes += 1.0;
                }
                if hit == HTLEFT as isize || hit == HTTOPLEFT as isize || hit == HTBOTTOMLEFT as isize {
                    ds += -dx / bw.max(1.0); axes += 1.0;
                }
                if hit == HTBOTTOM as isize || hit == HTBOTTOMLEFT as isize || hit == HTBOTTOMRIGHT as isize {
                    ds += dy / bh.max(1.0); axes += 1.0;
                }
                if hit == HTTOP as isize || hit == HTTOPLEFT as isize || hit == HTTOPRIGHT as isize {
                    ds += -dy / bh.max(1.0); axes += 1.0;
                }
                let s = (app.resize_start_scale + ds / axes.max(1.0)).clamp(0.65, 1.60);
                let nw = (WIN_W as f32 * app.base_dpi / 96.0 * s).round() as i32;
                let nh = (WIN_H as f32 * app.base_dpi / 96.0 * s).round() as i32;
                let left_side = hit == HTLEFT as isize || hit == HTTOPLEFT as isize || hit == HTBOTTOMLEFT as isize;
                let top_side = hit == HTTOP as isize || hit == HTTOPLEFT as isize || hit == HTTOPRIGHT as isize;
                let nx = if left_side { ox + ow - nw } else { ox };
                let ny = if top_side { oy + oh - nh } else { oy };
                let _ = SetWindowPos(hwnd, Some(HWND_TOPMOST), nx, ny, nw, nh, SWP_NOACTIVATE);
            }
            app.render();
            LRESULT(0)
        }
        // HTCAPTION / resize-edge presses land here (WM_NCHITTEST classified them): take
        // the mouse capture and drive the same drag in WM_MOUSEMOVE, instead of the
        // system sizing loop, whose edges are the window box edges — ours sit on the
        // visible frame inside a mostly transparent window.
        WM_NCLBUTTONDOWN => {
            let hit = wparam.0 as isize;
            let sx = (lparam.0 & 0xFFFF) as i16 as i32;
            let sy = ((lparam.0 >> 16) & 0xFFFF) as i16 as i32;
            let scale = app.dpi / 96.0;
            let x = (sx - app.pos.0) as f32 / scale;
            let y = (sy - app.pos.1) as f32 / scale;
            let mut pt = POINT::default();
            let _ = GetCursorPos(&mut pt);
            let resize_hits = [HTLEFT as isize, HTRIGHT as isize, HTTOP as isize, HTBOTTOM as isize,
                               HTTOPLEFT as isize, HTTOPRIGHT as isize, HTBOTTOMLEFT as isize, HTBOTTOMRIGHT as isize];
            if hit == HTCAPTION as isize && !app.locked {
                app.drag_mode = 1;
                app.drag_start = (pt.x, pt.y);
                app.drag_origin = app.pos;
                app.drag_from_orb = app.orb_rect.contains(x, y);
                let _ = SetCapture(hwnd);
                LRESULT(0)
            } else if !app.locked && resize_hits.contains(&hit) {
                let mut r = RECT::default();
                let _ = GetWindowRect(hwnd, &mut r);
                app.resize_start_rect = (r.left, r.top, (r.right - r.left).max(1), (r.bottom - r.top).max(1));
                app.resize_start_scale = app.widget_scale;
                app.resize_hit = hit;
                app.drag_mode = 3;
                app.drag_start = (pt.x, pt.y);
                app.drag_from_orb = false;
                let _ = SetCapture(hwnd);
                LRESULT(0)
            } else {
                DefWindowProcW(hwnd, msg, wparam, lparam)
            }
        }
        WM_LBUTTONUP | WM_NCLBUTTONUP if app.drag_mode != 0 => {
            app.finish_drag();
            LRESULT(0)
        }
        WM_MOUSEWHEEL => {
            if app.settings.is_some() {
                let delta = ((wparam.0 >> 16) & 0xFFFF) as i16;
                let plugin_rows = app.mcp_plugins.lock().map(|v| v.len()).unwrap_or(0);
                let max_scroll = (15 + KEY_SLOTS.len() + plugin_rows).saturating_sub(5);
                if delta < 0 {
                    app.settings_scroll = (app.settings_scroll + 1).min(max_scroll);
                } else if delta > 0 {
                    app.settings_scroll = app.settings_scroll.saturating_sub(1);
                }
                app.render();
            }
            LRESULT(0)
        }
        WM_LBUTTONDOWN => {
            let scale = app.dpi / 96.0;
            let x = ((lparam.0 & 0xFFFF) as i16 as f32) / scale;
            let y = (((lparam.0 >> 16) & 0xFFFF) as i16 as f32) / scale;
            if let Some((_, choice)) = app.choice_rects.iter()
                .find(|r| r.0.contains(x, y)).cloned()
            {
                let payload = serde_json::to_string(&choice).unwrap_or_default();
                let mut sh = app.shared.lock().unwrap();
                let sent = sh.proc.as_mut()
                    .and_then(|child| child.stdin.as_mut())
                    .map(|stdin| writeln!(stdin, "choice:{payload}").and_then(|_| stdin.flush()).is_ok())
                    .unwrap_or(false);
                if sent {
                    sh.question.clear();
                    sh.choices.clear();
                }
            } else if app.lock_rect.contains(x, y) {
                app.locked = !app.locked;
                app.persist_widget_settings();
            } else if app.settings_rect.contains(x, y) {
                if app.settings.is_some() { app.settings = None; } else { app.open_settings(); }
            } else if app.resize_rect.contains(x, y) && !app.locked {
                let mut pt = POINT::default();
                let _ = GetCursorPos(&mut pt);
                app.drag_mode = 2;
                app.drag_start = (pt.x, pt.y);
                app.drag_radius = app.orb_radius;
                let _ = SetCapture(hwnd);
            } else if app.orb_rect.contains(x, y) && app.locked {
                app.orb_pulse_at = Some(Instant::now());
                app.toggle_voice();
            } else if app.orb_rect.contains(x, y) && !app.locked {
                let mut pt = POINT::default();
                let _ = GetCursorPos(&mut pt);
                app.drag_mode = 1;
                app.drag_start = (pt.x, pt.y);
                app.drag_origin = app.pos;
                let _ = SetCapture(hwnd);
            } else if let Some((_, kind, dir)) = app.settings_rows.iter().find(|r| r.0.contains(x, y)).cloned() {
                app.cycle_setting(kind, dir == "<");
            } else if app.skin_prev_rect.contains(x, y) {
                app.cycle_skin(true);
            } else if app.skin_next_rect.contains(x, y) {
                app.cycle_skin(false);
            } else if app.copy_rect.contains(x, y) {
                let text = app.shared.lock().unwrap().caption.clone();
                set_clipboard(&text);
                app.copied_at = Some(Instant::now());
            } else if app.spk_rect.contains(x, y) {
                app.toggle_silent();
            } else if app.mic_rect.contains(x, y) {
                app.toggle_voice();
            } else if app.stop_rect.contains(x, y) {
                app.stop_running();
                app.editing = true;
                app.allow_focus(true);
                let _ = SetForegroundWindow(hwnd);
                let _ = SetFocus(Some(hwnd));
            } else if app.input_rect.contains(x, y) {
                let st = app.shared.lock().unwrap().state;
                let voice_on = app.shared.lock().unwrap().voice_on;
                if st != HudState::Working && !voice_on {
                    let fg = GetForegroundWindow();
                    if !fg.0.is_null() && fg != hwnd {
                        app.target = pick_target(fg, hwnd);
                    }
                    app.shared.lock().unwrap().state = HudState::Idle;
                    app.prewarm(app.target);
                }
                app.editing = true;
                app.allow_focus(true);
                let _ = SetForegroundWindow(hwnd);
                let _ = SetFocus(Some(hwnd));
            }
            app.render();
            LRESULT(0)
        }
        WM_HOTKEY => {
            match wparam.0 as i32 {
                HOTKEY_TOGGLE => app.toggle_bar(),
                HOTKEY_VOICE => app.toggle_voice(),
                _ => {}
            }
            app.render();
            LRESULT(0)
        }
        WM_CHAR => {
            app.on_char(wparam.0 as u32);
            app.render();
            LRESULT(0)
        }
        WM_ACTIVATE => {
            if (wparam.0 & 0xFFFF) == 0 {
                app.editing = false;
                app.allow_focus(false);
                app.render();
            }
            LRESULT(0)
        }
        WM_APP_FILM_TARGET if film() => {
            let h = HWND(wparam.0 as *mut _);
            if IsWindow(Some(h)).as_bool() {
                app.target = Some(h);
                app.show_bar();
            }
            app.render();
            LRESULT(0)
        }
        WM_APP_FILM_FORM if film() => {
            // 0 idle, 1 typing, 2 clicking, 3 looking, 4 opening, 5 thinking, 9 done
            const VERBS: [&str; 6] = ["", "Typing", "Clicking", "Looking", "Opening", "Thinking"];
            {
                let mut sh = app.shared.lock().unwrap();
                match wparam.0 {
                    0 => { sh.state = HudState::Idle; sh.activity = String::new(); }
                    9 => { sh.state = HudState::Done; }
                    i if i < VERBS.len() => { sh.state = HudState::Working; sh.activity = VERBS[i].to_string(); }
                    _ => {}
                }
            }
            app.render();
            LRESULT(0)
        }
        WM_APP_TRAY => {
            let ev = (lparam.0 & 0xFFFF) as u32;
            if ev == WM_LBUTTONUP {
                app.toggle_bar();
                app.render();
            } else if ev == WM_RBUTTONUP || ev == WM_CONTEXTMENU {
                if let Ok(menu) = CreatePopupMenu() {
                    let toggle_lbl = if app.visible { "Hide Nyx\0" } else { "Show Nyx\0" };
                    let t_w: Vec<u16> = toggle_lbl.encode_utf16().collect();
                    let s_w: Vec<u16> = "Settings\0".encode_utf16().collect();
                    let q_w: Vec<u16> = "Quit\0".encode_utf16().collect();
                    let _ = AppendMenuW(menu, MF_STRING, TRAY_CMD_TOGGLE, PCWSTR(t_w.as_ptr()));
                    let _ = AppendMenuW(menu, MF_STRING, TRAY_CMD_SETTINGS, PCWSTR(s_w.as_ptr()));
                    let _ = AppendMenuW(menu, MF_SEPARATOR, 0, PCWSTR::null());
                    let _ = AppendMenuW(menu, MF_STRING, TRAY_CMD_QUIT, PCWSTR(q_w.as_ptr()));
                    let mut pt = POINT::default();
                    let _ = GetCursorPos(&mut pt);
                    let _ = SetForegroundWindow(hwnd);
                    let _ = TrackPopupMenu(menu, TPM_RIGHTBUTTON | TPM_BOTTOMALIGN, pt.x, pt.y, Some(0), hwnd, None);
                    let _ = DestroyMenu(menu);
                }
            }
            LRESULT(0)
        }
        WM_COMMAND => {
            match wparam.0 & 0xFFFF {
                TRAY_CMD_TOGGLE => {
                    app.toggle_bar();
                    app.render();
                }
                TRAY_CMD_SETTINGS => {
                    if !app.visible {
                        app.show_bar();
                    }
                    app.open_settings();
                    app.render();
                }
                TRAY_CMD_QUIT => {
                    app.stop_running();
                    app.drop_warm();
                    remove_tray_icon(hwnd);
                    PostQuitMessage(0);
                }
                _ => {}
            }
            LRESULT(0)
        }
        WM_DESTROY => {
            remove_tray_icon(hwnd);
            PostQuitMessage(0);
            LRESULT(0)
        }
        WM_APP_DUCK if film() => LRESULT(0),     // filming: the bar sits clear of the window
        WM_APP_DUCK => {
            app.duck_until = Some(Instant::now() + Duration::from_millis(2500));
            let _ = ShowWindow(hwnd, SW_HIDE);
            LRESULT(0)
        }
        WM_TIMER | WM_APP_UPDATE => {
            // Click-through everywhere WM_NCHITTEST says HTTRANSPARENT (everything outside
            // the orb, bar, panel and resize grips). HTTRANSPARENT alone only passes clicks
            // to windows of this same thread, so the empty parts of the window swallowed
            // clicks meant for the app below (live: Amazon's checkbox could not be clicked
            // until the bar was moved away). WS_EX_TRANSPARENT really passes them. There is
            // no window region any more: the composition surface is transparent outside the
            // drawn shapes, and this toggle is the only thing deciding who gets the mouse.
            {
                let mut pt = POINT::default();
                let _ = GetCursorPos(&mut pt);
                let scale = app.dpi / 96.0;
                let x = (pt.x - app.pos.0) as f32 / scale;
                let y = (pt.y - app.pos.1) as f32 / scale;
                let over = app.visible && (app.drag_mode != 0 || app.hit_test(x, y) != HTTRANSPARENT as isize);
                let want_through = !over;
                if want_through != app.click_through {
                    app.click_through = want_through;
                    let ex = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
                    let t = WS_EX_TRANSPARENT.0 as isize;
                    let _ = SetWindowLongPtrW(hwnd, GWL_EXSTYLE, if want_through { ex | t } else { ex & !t });
                }
            }
            if let Some(t) = app.duck_until {
                if Instant::now() >= t {
                    app.duck_until = None;
                    if app.visible {
                        let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);
                    }
                }
            }
            app.render();
            LRESULT(0)
        }
        _ => DefWindowProcW(hwnd, msg, wparam, lparam),
    }
}

fn main() -> windows::core::Result<()> {
    unsafe {
        let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        let hinst = GetModuleHandleW(None)?;
        let cls = w!("NyxRustHud");
        let wc = WNDCLASSW {
            lpfnWndProc: Some(wnd_proc),
            hInstance: hinst.into(),
            hCursor: LoadCursorW(None, IDC_ARROW)?,
            lpszClassName: cls,
            ..Default::default()
        };
        RegisterClassW(&wc);

        let mr = monitor_rect_of(None);
        let ui_prefs: serde_json::Value = std::fs::read_to_string(nyx_root().join("results").join("settings.json")).ok()
            .and_then(|t| serde_json::from_str(&t).ok()).unwrap_or(serde_json::json!({}));
        let saved_widget_pos = ui_prefs.get("widget_x").and_then(|v| v.as_i64())
            .zip(ui_prefs.get("widget_y").and_then(|v| v.as_i64()));
        let custom_pos = saved_widget_pos.is_some();
        let locked = ui_prefs.get("widget_locked").and_then(|v| v.as_bool()).unwrap_or(false);
        let orb_radius = ui_prefs.get("orb_radius").and_then(|v| v.as_f64()).unwrap_or(34.0).clamp(22.0, 72.0) as f32;
        let widget_scale = ui_prefs.get("widget_scale").and_then(|v| v.as_f64()).unwrap_or(1.0).clamp(0.65, 1.60) as f32;
        let repeat_enabled = ui_prefs.get("repeat_enabled").and_then(|v| v.as_bool()).unwrap_or(false);
        let bg_style = ui_prefs.get("bg_style").and_then(|v| v.as_str())
            .filter(|s| ["None", "Matte", "Glass", "Crystal"].contains(s)).unwrap_or("None").to_string();
        let multi_window = ui_prefs.get("multi_window").and_then(|v| v.as_bool()).unwrap_or(false);
        let allow_user_clicks = ui_prefs.get("allow_user_clicks").and_then(|v| v.as_bool()).unwrap_or(false);
        let wake_word = ui_prefs.get("wake_word").and_then(|v| v.as_bool()).unwrap_or(false);
        let is_multi_child = std::env::var("NYX_MULTITASK_CHILD").map(|v| v == "1").unwrap_or(false);
        let initial_task = std::env::var("NYX_INITIAL_TASK").unwrap_or_default();
        let base_dpi;
        let ex = WS_EX_NOREDIRECTIONBITMAP | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE;
        let hwnd = CreateWindowExW(
            ex,
            cls,
            PCWSTR(w!("Nyx").as_ptr()),
            WS_POPUP, // no thick-frame/caption styles: there is no system frame to paint
            mr.0 + (mr.2 - mr.0 - WIN_W) / 2,
            mr.1 + 8,
            WIN_W,
            WIN_H,
            None,
            None,
            Some(hinst.into()),
            None,
        )?;
        // Fully transparent window: extend the DWM frame into the whole client area (-1)
        // so DWM never paints a border or backdrop behind the DirectComposition surface
        // (premultiplied alpha, cleared to 0,0,0,0 in gfx.rs). Move/resize zones are
        // purely WM_NCHITTEST's business now; the border-color guard below stays as a
        // belt-and-braces for any DWM border the popup might still grow on Windows 11.
        let full_client = MARGINS { cxLeftWidth: -1, cxRightWidth: -1, cyTopHeight: -1, cyBottomHeight: -1 };
        let _ = DwmExtendFrameIntoClientArea(hwnd, &full_client);
        let no_dwm_border = DWMWA_COLOR_NONE;
        let _ = DwmSetWindowAttribute(
            hwnd,
            DWMWA_BORDER_COLOR,
            &no_dwm_border as *const u32 as *const std::ffi::c_void,
            std::mem::size_of::<u32>() as u32,
        );

        // NYX_BAR_SCALE: size the bar for another screen (filming on a 4K display at 100%).
        base_dpi = (GetDpiForWindow(hwnd) as f32).max(96.0)
            * std::env::var("NYX_BAR_SCALE").ok().and_then(|v| v.parse::<f32>().ok()).unwrap_or(1.0);
        let dpi = base_dpi * widget_scale;
        let scale = dpi / 96.0;
        let px_w = (WIN_W as f32 * scale).round() as i32;
        let px_h = (WIN_H as f32 * scale).round() as i32;
        let base_x = saved_widget_pos.map(|p| p.0 as i32).unwrap_or(mr.0 + (mr.2 - mr.0 - px_w) / 2);
        let base_y = saved_widget_pos.map(|p| p.1 as i32).unwrap_or(mr.1 + 8);
        // Keep a delegated session visibly separate instead of spawning it directly over the parent.
        let pos_x = (base_x + if is_multi_child { 44 } else { 0 })
            .min(mr.2 - px_w - 8).max(mr.0 + 8);
        let pos_y = (base_y + if is_multi_child { 116 } else { 0 })
            .min(mr.3 - px_h - 8).max(mr.1 + 8);
        let _ = SetWindowPos(hwnd, Some(HWND_TOPMOST), pos_x, pos_y, px_w, px_h, SWP_NOACTIVATE);
        // Hidden from capture only while the agent runs (so it never sees itself);
        // otherwise Win+Shift+S and screen recorders can capture the bar.

        let mut gfx = Gfx::new(hwnd, px_w as u32, px_h as u32)?;
        gfx.capture_backdrop(pos_x, pos_y, px_w as u32, px_h as u32);

        let initial_target = pick_target(GetForegroundWindow(), hwnd);
        let mut app = Box::new(App {
            hwnd,
            gfx,
            dpi,
            base_dpi,
            widget_scale,
            pos: (pos_x, pos_y),
            t0: Instant::now(),
            last_frame: Instant::now(),
            last_back: Instant::now(),
            form: (0, 0, Instant::now()),
            visible: true,
            editing: false,
            input: initial_task.clone(),
            caret_x: -1.0,
            hidden_from_capture: false,
            click_through: false,
            duck_until: None,
            settings: None,
            settings_scroll: 0,
            editing_key: None,
            key_saved: [false; 5],
            brain: String::new(),
            voice_provider: std::fs::read_to_string(nyx_root().join("results").join("settings.json")).ok()
                .and_then(|t| serde_json::from_str::<serde_json::Value>(&t).ok())
                .and_then(|v| v.get("voice_provider").and_then(|x| x.as_str()).map(str::to_string))
                .filter(|s| ["Gemini Live", "OpenAI Realtime", "Grok Voice"].contains(&s.as_str()))
                .unwrap_or_else(|| "Gemini Live".to_string()),
            mouse_speed: std::fs::read_to_string(nyx_root().join("results").join("settings.json")).ok()
                .and_then(|t| serde_json::from_str::<serde_json::Value>(&t).ok())
                .and_then(|v| v.get("mouse_speed").and_then(|x| x.as_str()).map(str::to_string))
                .filter(|s| ["Slow", "Normal", "Fast"].contains(&s.as_str()))
                .unwrap_or_else(|| "Normal".to_string()),
            no_api_mode: std::fs::read_to_string(nyx_root().join("results").join("settings.json")).ok()
                .and_then(|t| serde_json::from_str::<serde_json::Value>(&t).ok())
                .and_then(|v| v.get("no_api_mode").and_then(|x| x.as_str()).map(str::to_string))
                .map(|s| match s.to_lowercase().as_str() { "on" => "On".to_string(), "off" => "Off".to_string(), _ => "Auto".to_string() })
                .unwrap_or_else(|| "Auto".to_string()),
            no_api_site: std::fs::read_to_string(nyx_root().join("results").join("settings.json")).ok()
                .and_then(|t| serde_json::from_str::<serde_json::Value>(&t).ok())
                .and_then(|v| v.get("no_api_site").and_then(|x| x.as_str()).map(str::to_string))
                .filter(|s| ["DeepSeek", "Qwen", "Google AI Mode"].contains(&s.as_str()))
                .unwrap_or_else(|| "DeepSeek".to_string()),
            perms: String::new(),
            orb_skin: std::fs::read_to_string(nyx_root().join("results").join("settings.json")).ok()
                .and_then(|t| serde_json::from_str::<serde_json::Value>(&t).ok())
                .and_then(|v| v.get("orb_skin").and_then(|x| x.as_str()).map(str::to_string))
                .filter(|s| ORB_SKINS.contains(&s.as_str())).unwrap_or_else(|| "Nyx".to_string()),
            settings_rows: Vec::new(),
            choice_rects: Vec::new(),
            devices: Arc::new(Mutex::new((Vec::new(), Vec::new()))),
            mcp_plugins: Arc::new(Mutex::new(Vec::new())),
            target: initial_target,
            cap_h: 0.0,
            pill_rect: Rect::default(),
            input_rect: Rect::default(),
            mic_rect: Rect::default(),
            stop_rect: Rect::default(),
            spk_rect: Rect::default(),
            silent: std::fs::read_to_string(nyx_root().join("results").join("settings.json")).ok()
                .and_then(|t| serde_json::from_str::<serde_json::Value>(&t).ok())
                .and_then(|v| v.get("silent").and_then(|b| b.as_bool())).unwrap_or(false),
            cap_rect: Rect::default(),
            orb_rect: Rect::default(),
            copy_rect: Rect::default(),
            skin_prev_rect: Rect::default(),
            skin_next_rect: Rect::default(),
            lock_rect: Rect::default(),
            resize_rect: Rect::default(),
            resize_corners: [Rect::default(); 4],
            frame_rect: Rect::default(),
            settings_rect: Rect::default(),
            orb_radius,
            locked,
            repeat_enabled,
            bg_style,
            multi_window,
            allow_user_clicks,
            wake_word,
            is_multi_child,
            orb_pulse_at: None,
            idle_hint_from: String::new(),
            idle_hint_to: String::new(),
            idle_hint_started: Instant::now(),
            idle_hint_due: Instant::now(),
            idle_hint_index: 0,
            custom_pos: custom_pos || is_multi_child,
            drag_mode: 0,
            drag_start: (0, 0),
            drag_origin: (pos_x, pos_y),
            drag_radius: orb_radius,
            drag_from_orb: false,
            resize_hit: 0,
            resize_start_rect: (0, 0, 0, 0),
            resize_start_scale: 1.0,
            copied_at: None,
            root_dir: nyx_root(),
            shared: Arc::new(Mutex::new(Shared {
                state: HudState::Idle,
                voice_on: false,
                caption: String::new(),
                caption_at: Instant::now(),
                activity: String::new(),
                transcript: String::new(),
                transcript_at: Instant::now(),
                card: false,
                question: String::new(),
                choices: Vec::new(),
                pending_text: Vec::new(),
                proc: None,
                warm: None,
                multi_spawned: 0,
                multi_children: Vec::new(),
            })),
        });

        SetWindowLongPtrW(hwnd, GWLP_USERDATA, &mut *app as *mut App as isize);
        // Start importing Python's Windows capture/audio stack while the HUD is already
        // appearing, so the first task does not pay the cold-start cost.
        if !film() && initial_task.trim().is_empty() { app.prewarm(app.target); }
        // Ctrl+Space opens the bar, Ctrl+Shift+Space talks (SLIP_HOTKEY_F8=1: F8 / Shift+F8).
        let (key, base) = if hotkey_f8() { (VK_F8, 0) } else { (VK_SPACE, MOD_CONTROL.0) };
        let _ = RegisterHotKey(Some(hwnd), HOTKEY_TOGGLE, HOT_KEY_MODIFIERS(base | MOD_NOREPEAT.0), key);
        let _ = RegisterHotKey(Some(hwnd), HOTKEY_VOICE, HOT_KEY_MODIFIERS(base | MOD_SHIFT.0 | MOD_NOREPEAT.0), key);

        if film() {
            app.visible = false;            // filming: appear only on the film display, when told
        } else {
            add_tray_icon(hwnd, hinst.into());
            app.render();
            let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);
            if !initial_task.trim().is_empty() {
                app.editing = false;
                app.submit();
                app.render();
            }
        }
        SetTimer(Some(hwnd), 1, 16, None);

        let mut msg = MSG::default();
        while GetMessageW(&mut msg, None, 0, 0).as_bool() {
            let _ = TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
        SetWindowLongPtrW(hwnd, GWLP_USERDATA, 0);
    }
    Ok(())
}


/// End a process and all its children (taskkill /T), without a console window.
fn kill_tree(pid: u32) {
    let _ = std::process::Command::new("taskkill")
        .args(["/T", "/F", "/PID", &pid.to_string()])
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .creation_flags(0x0800_0000)
        .status();
}
