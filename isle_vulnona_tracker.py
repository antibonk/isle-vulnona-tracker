"""Isle Vulnona Tracker.

Watches the Windows clipboard for location codes copied in The Isle (Evrima)
and sends them to VulnonaMAP (https://vulnona.com/game/map/) in a dedicated
Firefox window, so the map follows you without alt-tabbing out of the game.

The tool only reads the clipboard. It never touches the game process.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import logging.handlers
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

__version__ = "0.1.1"

APP_NAME = "IsleVulnonaTracker"
APP_TITLE = "Isle Vulnona Tracker"
DEFAULT_MAP_URL = "https://vulnona.com/game/map/#map=Gateway_v0.21.7"
DEFAULT_INPUT_SELECTOR = "#current_pos"
DEFAULT_SEARCH_BUTTON_SELECTOR = "#current_pos_submit"
INPUT_METHODS = ("events", "paste", "typing")

log = logging.getLogger(APP_NAME)


# ---------------------------------------------------------------------------
# Coordinate recognition
# ---------------------------------------------------------------------------

# Labels that may appear in location codes, e.g. "(X=..., Y=..., Z=...)" or
# the Legacy "(Lat: ... Long: ... Alt: ...)". They are stripped before checking.
_LABELS = re.compile(r"(?i)\b(?:lat|long|lon|alt|x|y|z)\b\s*[:=]?")
# What may remain after stripping labels: digits, signs, separators, brackets.
# \s also covers the non-breaking spaces some locales use as thousands separators.
_ALLOWED = re.compile(r"[0-9\s,.;()'+\-−]+")
_DIGIT_RUN = re.compile(r"\d+")
_LIST_SEPARATOR = re.compile(r"[,;\s]")
MAX_COORD_TEXT = 120


def looks_like_coordinates(text: Optional[str]) -> bool:
    """Return True if clipboard text looks like a location code.

    Accepts the Evrima code (``-396,757.688, -20,889.048, 27,760.469``) in any
    locale's number format, Vulnona's short code (``-396,-20``) and labelled
    forms. Rejects anything with words, URLs, single numbers or multiple lines,
    so ordinary copying never moves the map. Vulnona does the real parsing.
    """
    if not text:
        return False
    stripped = text.strip()
    if not stripped or len(stripped) > MAX_COORD_TEXT:
        return False
    if "\n" in stripped or "\r" in stripped:
        return False
    body = _LABELS.sub(" ", stripped).strip()
    if not body or not _ALLOWED.fullmatch(body):
        return False
    runs = _DIGIT_RUN.findall(body)
    if not 2 <= len(runs) <= 16:
        return False
    return bool(_LIST_SEPARATOR.search(body))


def normalize(text: str) -> str:
    """Collapse whitespace so the same code copied twice compares equal."""
    return " ".join(text.split())


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

@dataclass
class Settings:
    map_url: str = DEFAULT_MAP_URL
    remember_last_map_url: bool = True
    input_selector: str = DEFAULT_INPUT_SELECTOR
    search_button_selector: str = DEFAULT_SEARCH_BUTTON_SELECTOR
    input_method: str = "events"
    poll_interval_seconds: float = 0.25
    firefox_binary: str = ""
    window: Optional[dict] = None

    @classmethod
    def from_dict(cls, raw: dict) -> "Settings":
        known = {f.name for f in fields(cls)}
        s = cls(**{k: v for k, v in raw.items() if k in known})
        defaults = cls()
        if not isinstance(s.map_url, str) or not s.map_url.startswith(("http://", "https://", "file:")):
            log.warning("settings: map_url is not a web address; using the default")
            s.map_url = defaults.map_url
        if not isinstance(s.remember_last_map_url, bool):
            s.remember_last_map_url = defaults.remember_last_map_url
        if not isinstance(s.input_selector, str) or not s.input_selector.strip():
            s.input_selector = defaults.input_selector
        if not isinstance(s.search_button_selector, str):  # "" means: press Enter instead
            s.search_button_selector = defaults.search_button_selector
        if s.input_method not in INPUT_METHODS:
            log.warning("settings: input_method must be one of %s; using 'events'", ", ".join(INPUT_METHODS))
            s.input_method = defaults.input_method
        try:
            s.poll_interval_seconds = min(max(float(s.poll_interval_seconds), 0.05), 5.0)
        except (TypeError, ValueError):
            s.poll_interval_seconds = defaults.poll_interval_seconds
        if not isinstance(s.firefox_binary, str):
            s.firefox_binary = ""
        if s.window is not None and not _valid_rect(s.window):
            s.window = None
        return s


def _valid_rect(rect: object) -> bool:
    return isinstance(rect, dict) and all(
        isinstance(rect.get(k), int) and not isinstance(rect.get(k), bool)
        for k in ("x", "y", "width", "height")
    )


class SettingsStore:
    """settings.json on disk. Updates merge into the file, keeping manual edits."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def load(self) -> Settings:
        with self._lock:
            if not self.path.exists():
                settings = Settings()
                self._write(asdict(settings))
                return settings
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("not a JSON object")
            except (OSError, ValueError) as exc:
                backup = self.path.with_name(self.path.name + ".broken")
                log.warning("Couldn't read %s (%s). Starting from defaults; the old file is kept as %s",
                            self.path.name, exc, backup.name)
                try:
                    os.replace(self.path, backup)
                except OSError:
                    pass
                settings = Settings()
                self._write(asdict(settings))
                return settings
            return Settings.from_dict(raw)

    def update(self, **changes) -> None:
        with self._lock:
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raw = asdict(Settings())
            except (OSError, ValueError):
                raw = asdict(Settings())
            raw.update(changes)
            self._write(raw)

    def _write(self, raw: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)


# ---------------------------------------------------------------------------
# Windows helpers (clipboard, monitors, single instance, message box)
# ---------------------------------------------------------------------------

class WindowsClipboard:
    """Reads the Windows clipboard through the Win32 API (no extra packages)."""

    CF_UNICODETEXT = 13
    MAX_CHARS = 4096  # location codes are short; bigger clipboards are skipped anyway

    def __init__(self) -> None:
        from ctypes import wintypes

        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        u, k = self._user32, self._kernel32
        u.GetClipboardSequenceNumber.argtypes = []
        u.GetClipboardSequenceNumber.restype = wintypes.DWORD
        u.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
        u.IsClipboardFormatAvailable.restype = wintypes.BOOL
        u.OpenClipboard.argtypes = [wintypes.HWND]
        u.OpenClipboard.restype = wintypes.BOOL
        u.CloseClipboard.argtypes = []
        u.CloseClipboard.restype = wintypes.BOOL
        u.GetClipboardData.argtypes = [wintypes.UINT]
        u.GetClipboardData.restype = wintypes.HANDLE
        k.GlobalLock.argtypes = [wintypes.HGLOBAL]
        k.GlobalLock.restype = ctypes.c_void_p
        k.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        k.GlobalUnlock.restype = wintypes.BOOL
        k.GlobalSize.argtypes = [wintypes.HGLOBAL]
        k.GlobalSize.restype = ctypes.c_size_t

    def sequence(self) -> int:
        """Changes every time anything is copied; cheap to poll."""
        return int(self._user32.GetClipboardSequenceNumber())

    def read_text(self) -> Optional[str]:
        u, k = self._user32, self._kernel32
        if not u.IsClipboardFormatAvailable(self.CF_UNICODETEXT):
            return None
        for _ in range(10):  # another program may hold the clipboard for a moment
            if u.OpenClipboard(None):
                break
            time.sleep(0.02)
        else:
            return None
        try:
            handle = u.GetClipboardData(self.CF_UNICODETEXT)
            if not handle:
                return None
            ptr = k.GlobalLock(handle)
            if not ptr:
                return None
            try:
                chars = min(k.GlobalSize(handle) // 2, self.MAX_CHARS)
                return ctypes.wstring_at(ptr, chars).split("\x00", 1)[0]
            finally:
                k.GlobalUnlock(handle)
        finally:
            u.CloseClipboard()


def point_on_screen(x: int, y: int) -> bool:
    """True if the point is on a connected monitor (always True off Windows)."""
    if os.name != "nt":
        return True
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    user32.MonitorFromPoint.restype = wintypes.HMONITOR
    return bool(user32.MonitorFromPoint(wintypes.POINT(x, y), 0))  # 0 = MONITOR_DEFAULTTONULL


def allow_foreground_switch() -> None:
    """Let Firefox come to the front when the user clicks 'Show map'."""
    if os.name == "nt":
        try:
            ctypes.windll.user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
        except Exception:
            pass


def acquire_single_instance():
    """Return a mutex handle, or None if another copy is already running."""
    if os.name != "nt":
        return object()
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel32.CreateMutexW(None, False, "Local\\" + APP_NAME)
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        return None
    return handle


def message_box(text: str, error: bool = False) -> None:
    if os.name == "nt":
        flags = 0x10 if error else 0x40  # MB_ICONERROR / MB_ICONINFORMATION
        ctypes.windll.user32.MessageBoxW(None, text, APP_TITLE, flags)
    else:
        print(text, file=sys.stderr)


def open_folder(path: Path) -> None:
    if os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(path)])


def data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    path = Path(base) / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def short_error(exc: BaseException) -> str:
    msg = getattr(exc, "msg", None) or str(exc) or type(exc).__name__
    first = msg.strip().splitlines()[0] if msg.strip() else type(exc).__name__
    return first if len(first) <= 120 else first[:117] + "..."


# ---------------------------------------------------------------------------
# Firefox / VulnonaMAP
# ---------------------------------------------------------------------------

# Prefs for the tracker's own Firefox profile, rewritten on every launch.
USER_JS = """// Written by Isle Vulnona Tracker on every launch. Edit settings.json instead.
user_pref("marionette.port", 0);
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("browser.startup.homepage_override.mstone", "ignore");
user_pref("startup.homepage_welcome_url", "");
user_pref("startup.homepage_welcome_url.additional", "");
user_pref("browser.aboutwelcome.enabled", false);
user_pref("datareporting.policy.dataSubmissionPolicyBypassNotification", true);
user_pref("toolkit.telemetry.reportingpolicy.firstRun", false);
user_pref("browser.tabs.warnOnClose", false);
user_pref("browser.sessionstore.resume_from_crash", false);
"""

# Fills the Location box like a paste, then clicks the search button, all
# without moving keyboard focus. If the button isn't found it falls back to
# simulated Enter and submit events. Returns "clicked" or "enter".
FILL_SCRIPT = r"""
const el = arguments[0], text = arguments[1], buttonSelector = arguments[2];
const fire = (ev, extra) => {
  for (const [k, v] of Object.entries(extra || {})) {
    try { Object.defineProperty(ev, k, {get: () => v}); } catch (e) {}
  }
  el.dispatchEvent(ev);
};
let data = null;
try { data = new DataTransfer(); data.setData('text/plain', text); } catch (e) {}
try { fire(new ClipboardEvent('paste', {bubbles: true, cancelable: true, clipboardData: data})); } catch (e) {}
el.value = text;
fire(new InputEvent('input', {bubbles: true, inputType: 'insertFromPaste', data: text}));
fire(new Event('change', {bubbles: true}));
const button = buttonSelector ? document.querySelector(buttonSelector) : null;
if (button) {
  button.click();  // same as clicking the magnifier by hand
  return 'clicked';
}
for (const type of ['keydown', 'keypress', 'keyup']) {
  fire(new KeyboardEvent(type, {key: 'Enter', code: 'Enter', bubbles: true, cancelable: true}),
       {keyCode: 13, which: 13, charCode: type === 'keypress' ? 13 : 0});
}
if (el.form) {
  // Let the page's submit handlers run, but never let our event navigate away.
  const ev = new Event('submit', {bubbles: true, cancelable: true});
  el.form.addEventListener('submit', e => { if (e === ev) e.preventDefault(); }, {once: true});
  el.form.dispatchEvent(ev);
}
return 'enter';
"""


def is_vulnona_map_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = parts.hostname or ""
    return (host == "vulnona.com" or host.endswith(".vulnona.com")) and parts.path in (
        "/game/map", "/game/map/", "/game/map/index.html")


def _configure_selenium_environment() -> None:
    os.environ.setdefault("SE_AVOID_STATS", "true")  # no usage stats from Selenium Manager
    if getattr(sys, "frozen", False):
        bundled = Path(getattr(sys, "_MEIPASS", "")) / "selenium" / "webdriver" / "common" / "windows" / "selenium-manager.exe"
        if bundled.is_file():
            os.environ.setdefault("SE_MANAGER_PATH", str(bundled))


class MapBrowser:
    """A Firefox window with its own saved profile, showing VulnonaMAP."""

    ELEMENT_WAIT_SECONDS = 20

    def __init__(self, profile_dir: Path, settings: Settings, *, headless: bool = False,
                 is_map_url: Callable[[str], bool] = is_vulnona_map_url):
        self.profile_dir = profile_dir
        self.settings = settings
        self.headless = headless
        self.is_map_url = is_map_url
        self.driver = None
        self._warned_no_button = False

    @property
    def running(self) -> bool:
        return self.driver is not None

    def start(self) -> None:
        _configure_selenium_environment()
        # Direct module imports (not selenium.webdriver.Firefox, which is lazily
        # loaded) so PyInstaller can see them.
        from selenium.webdriver.firefox.options import Options
        from selenium.webdriver.firefox.service import Service
        from selenium.webdriver.firefox.webdriver import WebDriver as FirefoxDriver

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        (self.profile_dir / "user.js").write_text(USER_JS, encoding="utf-8")

        options = Options()
        options.add_argument("-profile")
        options.add_argument(str(self.profile_dir))
        if self.headless:
            options.add_argument("-headless")
        if self.settings.firefox_binary:
            options.binary_location = self.settings.firefox_binary

        service_kwargs = {}
        if os.name == "nt":
            service_kwargs["creation_flags"] = subprocess.CREATE_NO_WINDOW  # no console flash
        service = Service(log_output=subprocess.DEVNULL, **service_kwargs)

        log.info("Starting Firefox (profile: %s)", self.profile_dir)
        self.driver = FirefoxDriver(options=options, service=service)
        if not self.headless:
            self._restore_window()
        self.driver.get(self.settings.map_url)

    def _restore_window(self) -> None:
        rect = self.settings.window
        if not rect:
            return
        if not point_on_screen(rect["x"] + rect["width"] // 2, rect["y"] + 20):
            log.info("Saved window position is off-screen (monitor unplugged?); using the default")
            return
        try:
            self.driver.set_window_rect(**rect)
        except Exception as exc:
            log.warning("Couldn't restore the window position: %s", short_error(exc))

    def alive(self) -> bool:
        if self.driver is None:
            return False
        try:
            return bool(self.driver.window_handles)
        except Exception:
            return False

    def _focus_map_tab(self) -> None:
        """Make the Vulnona tab current, opening one if it was closed."""
        from selenium.common.exceptions import NoSuchWindowException

        d = self.driver
        try:
            if self.is_map_url(d.current_url):
                return
        except NoSuchWindowException:
            pass
        for handle in d.window_handles:
            d.switch_to.window(handle)
            if self.is_map_url(d.current_url):
                return
        log.info("No map tab found; opening one")
        d.switch_to.new_window("tab")
        d.get(self.settings.map_url)

    def send(self, text: str) -> None:
        from selenium.common.exceptions import TimeoutException
        from selenium.webdriver.common.by import By
        from selenium.webdriver.common.keys import Keys
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.webdriver.support.ui import WebDriverWait

        self._focus_map_tab()
        selector = self.settings.input_selector
        try:
            box = WebDriverWait(self.driver, self.ELEMENT_WAIT_SECONDS).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, selector)))
        except TimeoutException:
            raise RuntimeError(f"Couldn't find the Location box ({selector}) on the map page") from None

        method = self.settings.input_method
        if method == "events":
            button = self.settings.search_button_selector
            result = self.driver.execute_script(FILL_SCRIPT, box, text, button)
            if button and result != "clicked" and not self._warned_no_button:
                self._warned_no_button = True
                log.warning("Search button %s not found on the page; pressing Enter instead", button)
        elif method == "typing":
            self.driver.execute_script("arguments[0].value = '';", box)
            box.send_keys(text + Keys.ENTER)
        elif method == "paste":  # pastes the real clipboard, like Ctrl+V by hand
            self.driver.execute_script("arguments[0].value = '';", box)
            box.send_keys(Keys.CONTROL, "v")
            box.send_keys(Keys.ENTER)
        else:
            raise ValueError(f"Unknown input_method {method!r}")

    def window_rect(self) -> Optional[dict]:
        r = self.driver.get_window_rect()
        rect = {k: int(r[k]) for k in ("x", "y", "width", "height")}
        if rect["x"] <= -10000 or rect["y"] <= -10000 or rect["width"] < 200 or rect["height"] < 150:
            return None  # minimized
        return rect

    def current_map_url(self) -> Optional[str]:
        url = self.driver.current_url
        return url if self.is_map_url(url) else None

    def show(self) -> None:
        self._focus_map_tab()
        allow_foreground_switch()
        if self.window_rect() is None:  # minimized: setting the rect restores it
            self.driver.set_window_rect(**(self.settings.window or {"width": 1280, "height": 900}))
        self.driver.switch_to.window(self.driver.current_window_handle)

    def quit(self) -> None:
        driver, self.driver = self.driver, None
        if driver is not None:
            try:
                driver.quit()
            except Exception as exc:
                log.debug("Ignoring error while closing Firefox: %s", short_error(exc))


# ---------------------------------------------------------------------------
# Tracker (background worker)
# ---------------------------------------------------------------------------

@dataclass
class Status:
    state: str = "starting"  # starting | running | paused | map_closed | error
    message: str = "Starting..."
    last_coords: Optional[str] = None
    last_time: Optional[float] = None


class Tracker:
    """Watches the clipboard and keeps the map in sync. Runs on its own thread;
    other threads talk to it through request()/stop()."""

    BROWSER_CHECK_SECONDS = 5.0

    def __init__(self, store: SettingsStore, settings: Settings, clipboard,
                 browser_factory: Callable[[Settings], MapBrowser],
                 on_status: Optional[Callable[[], None]] = None):
        self.store = store
        self.settings = settings
        self.clipboard = clipboard
        self.browser_factory = browser_factory
        self.on_status = on_status or (lambda: None)
        self.browser: Optional[MapBrowser] = None
        self.paused = False
        self.status = Status()
        self._commands: "queue.Queue[str]" = queue.Queue()
        self._stop = threading.Event()
        self._last_seq: Optional[int] = None
        self._last_sent: Optional[str] = None
        self._next_check = 0.0

    # -- called from other threads ------------------------------------------
    def request(self, command: str) -> None:
        self._commands.put(command)

    def stop(self) -> None:
        self._stop.set()

    # -- worker -------------------------------------------------------------
    def run(self) -> None:
        try:
            self.startup()
            while not self._stop.is_set():
                self.tick()
                self._stop.wait(self.settings.poll_interval_seconds)
        except Exception as exc:
            log.exception("Tracker stopped unexpectedly")
            self._set_status("error", f"Stopped: {short_error(exc)}")
        finally:
            self.shutdown()

    def startup(self) -> None:
        # Whatever is on the clipboard at launch is old; only react to new copies.
        self._last_seq = self.clipboard.sequence()
        self._ensure_browser()
        self._next_check = time.monotonic() + self.BROWSER_CHECK_SECONDS

    def tick(self) -> None:
        self._run_commands()
        seq = self.clipboard.sequence()
        if seq != self._last_seq:
            self._last_seq = seq
            if not self.paused:
                self._on_clipboard(self.clipboard.read_text())
        now = time.monotonic()
        if now >= self._next_check:
            self._next_check = now + self.BROWSER_CHECK_SECONDS
            self._remember_browser_state()

    def shutdown(self) -> None:
        self._remember_browser_state()
        self._close_browser()

    def _run_commands(self) -> None:
        while True:
            try:
                command = self._commands.get_nowait()
            except queue.Empty:
                return
            if command == "pause":
                self.paused = True
                log.info("Paused")
                self._set_idle_status()
            elif command == "resume":
                self.paused = False
                log.info("Resumed")
                self._set_idle_status()
            elif command == "show":
                if self._ensure_browser():
                    try:
                        self.browser.show()
                    except Exception as exc:
                        log.warning("Couldn't show the map: %s", short_error(exc))
                        if not self.browser.alive():
                            self._close_browser()
                            if self._ensure_browser():
                                self.browser.show()

    def _on_clipboard(self, text: Optional[str]) -> None:
        if not looks_like_coordinates(text):
            log.debug("Ignored clipboard text that isn't a location code")
            return
        key = normalize(text)
        if key == self._last_sent:
            log.debug("Same location as last time; skipped")
            return
        if self._send(text.strip()):
            self._last_sent = key

    def _send(self, text: str) -> bool:
        for attempt in (1, 2):
            if not self._ensure_browser():
                return False
            try:
                self.browser.send(text)
            except Exception as exc:
                if not self.browser.alive() and attempt == 1:
                    log.info("Map window is gone; reopening it")
                    self._close_browser()
                    continue
                log.warning("Couldn't update the map: %s", short_error(exc))
                self._set_status("error", f"Couldn't update the map: {short_error(exc)}")
                return False
            log.info("Sent %s", text)
            self.status.last_coords = text
            self.status.last_time = time.time()
            self._set_idle_status()
            return True
        return False

    def _ensure_browser(self) -> bool:
        if self.browser is not None and self.browser.running:
            return True
        self._set_status("starting", "Opening the map...")
        try:
            self.browser = self.browser_factory(self.settings)
            self.browser.start()
        except Exception as exc:
            log.exception("Couldn't start Firefox")
            self._close_browser()
            self._set_status("error", f"Couldn't start Firefox: {short_error(exc)}")
            return False
        self._set_idle_status()
        return True

    def _close_browser(self) -> None:
        browser, self.browser = self.browser, None
        if browser is not None:
            browser.quit()

    def _remember_browser_state(self) -> None:
        """Save window position and map URL; notice if the window was closed."""
        if self.browser is None or not self.browser.running:
            return
        try:
            rect = None if self.browser.headless else self.browser.window_rect()
            url = self.browser.current_map_url()
        except Exception:
            if not self.browser.alive():
                log.info("Map window was closed")
                self._close_browser()
                self._set_idle_status()
            return
        changes = {}
        if rect and rect != self.settings.window:
            self.settings.window = rect
            changes["window"] = rect
        if url and self.settings.remember_last_map_url and url != self.settings.map_url:
            self.settings.map_url = url
            changes["map_url"] = url
        if changes:
            try:
                self.store.update(**changes)
            except OSError as exc:
                log.warning("Couldn't save settings: %s", exc)

    def _set_idle_status(self) -> None:
        if self.paused:
            self._set_status("paused", "Paused")
        elif self.browser is None or not self.browser.running:
            self._set_status("map_closed", "Map closed. It reopens on your next copy.")
        else:
            self._set_status("running", "Watching the clipboard")

    def _set_status(self, state: str, message: str) -> None:
        self.status.state = state
        self.status.message = message
        try:
            self.on_status()
        except Exception:
            log.debug("Status callback failed", exc_info=True)


# ---------------------------------------------------------------------------
# Tray icon
# ---------------------------------------------------------------------------

STATE_COLORS = {
    "running": (46, 182, 125),
    "paused": (138, 143, 152),
    "starting": (240, 180, 41),
    "map_closed": (240, 180, 41),
    "error": (229, 72, 77),
}


def make_icon_image(rgb=(46, 182, 125), size: int = 64):
    """A map pin in the given color (drawn at runtime, no image files needed)."""
    from PIL import Image, ImageDraw

    scale = 4  # draw large, then shrink for smooth edges
    s = size * scale / 64
    img = Image.new("RGBA", (size * scale, size * scale), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    outline = (24, 24, 24, 255)
    d.ellipse([10 * s, 2 * s, 54 * s, 46 * s], fill=outline)
    d.polygon([(13 * s, 32 * s), (51 * s, 32 * s), (32 * s, 63 * s)], fill=outline)
    d.ellipse([13 * s, 5 * s, 51 * s, 43 * s], fill=tuple(rgb) + (255,))
    d.polygon([(17 * s, 33 * s), (47 * s, 33 * s), (32 * s, 58 * s)], fill=tuple(rgb) + (255,))
    d.ellipse([24 * s, 16 * s, 40 * s, 32 * s], fill=(255, 255, 255, 255))
    return img.resize((size, size), Image.LANCZOS)


def write_icon_file(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = make_icon_image(size=256)
    img.save(path, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])


class TrayApp:
    def __init__(self, tracker: Tracker, folder: Path):
        import pystray

        self.tracker = tracker
        self.folder = folder
        self._icons = {state: make_icon_image(rgb) for state, rgb in STATE_COLORS.items()}
        self._lock = threading.Lock()
        self._worker: Optional[threading.Thread] = None
        menu = pystray.Menu(
            pystray.MenuItem(lambda item: self._last_text(), None, enabled=False),
            pystray.MenuItem(lambda item: self.tracker.status.message, None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Show map", self._show, default=True),
            pystray.MenuItem("Pause", self._toggle_pause, checked=lambda item: self.tracker.paused),
            pystray.MenuItem("Open settings folder", self._open_folder),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", self._quit),
        )
        self.icon = pystray.Icon(APP_NAME, self._icons["starting"], APP_TITLE, menu)
        self._last_state = "starting"
        tracker.on_status = self.refresh

    def run(self) -> None:
        self.icon.run(setup=self._setup)

    def _setup(self, icon) -> None:
        icon.visible = True
        self._worker = threading.Thread(target=self.tracker.run, name="tracker", daemon=True)
        self._worker.start()

    def _last_text(self) -> str:
        st = self.tracker.status
        if not st.last_coords:
            return "No location sent yet"
        return f"Last: {st.last_coords}  ({time.strftime('%H:%M:%S', time.localtime(st.last_time))})"

    def refresh(self) -> None:
        with self._lock:
            st = self.tracker.status
            self.icon.icon = self._icons.get(st.state, self._icons["error"])
            self.icon.title = f"{APP_TITLE}: {st.message}"[:120]
            try:
                self.icon.update_menu()
            except Exception:
                log.debug("Menu refresh failed", exc_info=True)
            if st.state == "error" and self._last_state != "error":
                try:  # Windows hides these while a game is fullscreen
                    self.icon.notify(st.message, APP_TITLE)
                except Exception:
                    log.debug("Notification failed", exc_info=True)
            self._last_state = st.state

    def _show(self, icon, item) -> None:
        allow_foreground_switch()
        self.tracker.request("show")

    def _toggle_pause(self, icon, item) -> None:
        self.tracker.request("resume" if self.tracker.paused else "pause")

    def _open_folder(self, icon, item) -> None:
        open_folder(self.folder)

    def _quit(self, icon, item) -> None:
        self.icon.title = f"{APP_TITLE}: closing..."
        self.tracker.stop()
        threading.Thread(target=self._finish, daemon=True).start()

    def _finish(self) -> None:
        if self._worker is not None:
            self._worker.join(timeout=20)
        self.icon.stop()


# ---------------------------------------------------------------------------
# Self-test (used by the build to check Firefox automation end to end)
# ---------------------------------------------------------------------------

SELF_TEST_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>isle-selftest</title></head><body>
<form id="f"><input type="text" id="current_pos" value="" wrap="off" placeholder="xxx, yyy"><input type="submit" value="S" id="current_pos_submit"></form>
<script>
window.__events = [];
const el = document.getElementById('current_pos');
for (const t of ['paste', 'input', 'change', 'keydown', 'keypress', 'keyup']) {
  el.addEventListener(t, e => window.__events.push({
    type: t, value: el.value, key: e.key || null, keyCode: e.keyCode || 0,
    clip: e.clipboardData ? e.clipboardData.getData('text/plain') : null}));
}
document.getElementById('current_pos_submit').addEventListener('click',
  e => window.__events.push({type: 'click', value: el.value}));
document.getElementById('f').addEventListener('submit', e => {
  // Like Vulnona, the page cancels its own submit. With __letSubmit set it
  // doesn't, so a real submission would reload the page and wipe __events.
  if (!window.__letSubmit) e.preventDefault();
  window.__events.push({type: 'submit', value: el.value});
});
</script></body></html>
"""

SELF_TEST_CODE = "-396,757.688, -20,889.048, 27,760.469"


# (name, input_method, search_button_selector, page lets submits through)
SELF_TEST_CASES = {
    1: [("events-button", "events", DEFAULT_SEARCH_BUTTON_SELECTOR, False),
        ("events-enter", "events", "", True),
        ("typing", "typing", DEFAULT_SEARCH_BUTTON_SELECTOR, False)],
    2: [("events-button", "events", DEFAULT_SEARCH_BUTTON_SELECTOR, False)],
}


def _check_events(events: list, case: str) -> list:
    problems = []

    def has(predicate) -> bool:
        return any(predicate(e) for e in events)

    def need(ok: bool, what: str) -> None:
        if not ok:
            problems.append(f"{case}: {what}")

    need(has(lambda e: e["type"] in ("input", "keyup") and e["value"] == SELF_TEST_CODE),
         "box never held the full code")
    need(has(lambda e: e["type"] == "submit" and e["value"] == SELF_TEST_CODE),
         "form was not submitted with the full code")
    if case.startswith("events"):
        # Firefox empties clipboardData on synthetic paste events, so only check it fired.
        need(has(lambda e: e["type"] == "paste"), "no paste event")
        need(has(lambda e: e["type"] == "change"), "no change event")
    if case == "events-button":
        need(has(lambda e: e["type"] == "click" and e["value"] == SELF_TEST_CODE), "search button not clicked")
        need(not has(lambda e: e["type"] == "keydown"), "sent Enter even though the button was clicked")
    else:
        need(has(lambda e: e["type"] == "keydown" and e["key"] == "Enter" and e["keyCode"] == 13),
             "no Enter keydown with keyCode 13")
    return problems


def self_test(report_path: Optional[str]) -> int:
    report = {"version": __version__, "frozen": bool(getattr(sys, "frozen", False)), "checks": {}, "problems": []}
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        page = tmp / "isle-selftest.html"
        page.write_text(SELF_TEST_PAGE, encoding="utf-8")
        profile = tmp / "profile"
        settings = Settings(map_url=page.as_uri(), remember_last_map_url=False)
        for run in (1, 2):  # run twice to prove the saved profile is reused
            browser = MapBrowser(profile, settings, headless=True, is_map_url=lambda u: "isle-selftest" in u)
            try:
                browser.start()
                for case, method, button, let_submit in SELF_TEST_CASES[run]:
                    settings.input_method = method
                    settings.search_button_selector = button
                    token = f"{run}-{case}"
                    browser.driver.execute_script(
                        "window.__events = []; window.__letSubmit = arguments[0]; window.__token = arguments[1];"
                        "document.getElementById('current_pos').value = '';", let_submit, token)
                    browser.send(SELF_TEST_CODE)
                    time.sleep(0.5)  # give a (wrong) form submission time to reload the page
                    events = browser.driver.execute_script(
                        "return window.__token === arguments[0] ? window.__events : null;", token)
                    report["checks"][f"run{run}_{case}"] = events
                    if events is None:
                        report["problems"].append(f"{case}: the form was really submitted (page reloaded)")
                    else:
                        report["problems"] += _check_events(events, case)
                report["checks"][f"run{run}_rect"] = browser.window_rect()
            except Exception as exc:
                report["problems"].append(f"run {run}: {type(exc).__name__}: {short_error(exc)}")
                log.exception("Self-test run %d failed", run)
            finally:
                browser.quit()
            if run == 1:
                if not (profile / "prefs.js").exists():
                    report["problems"].append("profile folder was not used (no prefs.js after first run)")
    report["ok"] = not report["problems"]
    text = json.dumps(report, indent=2)
    if report_path and report_path != "-":
        Path(report_path).write_text(text, encoding="utf-8")
    if sys.stdout is not None:
        print(text)
    return 0 if report["ok"] else 1


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def setup_logging(log_file: Optional[Path], debug: bool = False) -> None:
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    if log_file is not None:
        handler = logging.handlers.RotatingFileHandler(log_file, maxBytes=512_000, backupCount=1, encoding="utf-8")
        handler.setFormatter(fmt)
        root.addHandler(handler)
    if sys.stderr is not None:
        console = logging.StreamHandler()
        console.setFormatter(fmt)
        root.addHandler(console)
    for noisy in ("selenium", "urllib3", "PIL"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(prog=APP_NAME, description="Sends The Isle location codes from your clipboard to VulnonaMAP.")
    parser.add_argument("--debug", action="store_true", help="verbose log")
    parser.add_argument("--self-test", metavar="REPORT", nargs="?", const="-",
                        help="check Firefox automation with a headless browser and exit")
    parser.add_argument("--write-icon", metavar="PATH", help=argparse.SUPPRESS)
    parser.add_argument("--version", action="store_true", help="print the version and exit")
    args = parser.parse_args(argv)

    if args.version:
        if sys.stdout is not None:
            print(__version__)
        return 0
    if args.write_icon:
        write_icon_file(Path(args.write_icon))
        return 0
    if args.self_test:
        setup_logging(Path(args.self_test + ".log") if args.self_test != "-" else None, debug=True)
        return self_test(args.self_test)

    if os.name != "nt":
        print("Isle Vulnona Tracker runs on Windows.", file=sys.stderr)
        return 2

    folder = data_dir()
    setup_logging(folder / "tracker.log", debug=args.debug)
    log.info("%s %s starting", APP_TITLE, __version__)

    mutex = acquire_single_instance()
    if mutex is None:
        message_box(f"{APP_TITLE} is already running. Look for the pin icon in the system tray.")
        return 0

    store = SettingsStore(folder / "settings.json")
    settings = store.load()
    profile_dir = folder / "firefox-profile"
    tracker = Tracker(store, settings, WindowsClipboard(), lambda s: MapBrowser(profile_dir, s))
    tray = TrayApp(tracker, folder)
    try:
        tray.run()
    except Exception as exc:
        log.exception("Tray icon failed")
        message_box(f"{APP_TITLE} hit an error and has to close:\n\n{short_error(exc)}\n\nDetails: {folder / 'tracker.log'}", error=True)
        return 1
    finally:
        tracker.stop()
    log.info("Closed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
