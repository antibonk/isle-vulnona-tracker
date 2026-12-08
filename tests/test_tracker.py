import json

import pytest

from isle_vulnona_tracker import SettingsStore, Tracker

CODE_A = "-396,757.688, -20,889.048, 27,760.469"
CODE_B = "-401,002.120, -18,334.500, 27,912.004"


class FakeClipboard:
    def __init__(self, text=None):
        self.seq = 1
        self.text = text

    def copy(self, text):
        self.seq += 1
        self.text = text

    def sequence(self):
        return self.seq

    def read_text(self):
        return self.text


class FakeBrowser:
    def __init__(self, settings):
        self.settings = settings
        self.headless = False
        self.driver = None
        self.open = False
        self.sent = []
        self.shown = 0
        self.rect = {"x": 1920, "y": 0, "width": 1280, "height": 1040}
        self.url = settings.map_url

    @property
    def running(self):
        return self.driver is not None

    def start(self):
        self.driver = object()
        self.open = True

    def alive(self):
        return self.running and self.open

    def send(self, text):
        if not self.open:
            raise RuntimeError("Browsing context has been discarded")
        self.sent.append(text)

    def window_rect(self):
        if not self.open:
            raise RuntimeError("gone")
        return dict(self.rect)

    def current_map_url(self):
        if not self.open:
            raise RuntimeError("gone")
        return self.url

    def show(self):
        self.shown += 1

    def quit(self):
        self.driver = None
        self.open = False


@pytest.fixture
def env(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    settings = store.load()
    clipboard = FakeClipboard()
    browsers = []

    def factory(s):
        b = FakeBrowser(s)
        browsers.append(b)
        return b

    tracker = Tracker(store, settings, clipboard, factory)
    tracker.startup()
    return tracker, clipboard, browsers, store


def copy_and_tick(tracker, clipboard, text):
    clipboard.copy(text)
    tracker.tick()


def all_sent(browsers):
    return [t for b in browsers for t in b.sent]


def test_opens_map_at_startup(env):
    tracker, _, browsers, _ = env
    assert len(browsers) == 1 and browsers[0].running
    assert tracker.status.state == "running"


def test_sends_new_location(env):
    tracker, clipboard, browsers, _ = env
    copy_and_tick(tracker, clipboard, CODE_A + "\r\n")
    assert all_sent(browsers) == [CODE_A]
    assert tracker.status.last_coords == CODE_A


def test_ignores_what_was_on_clipboard_at_launch(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    clipboard = FakeClipboard(CODE_A)
    browsers = []
    tracker = Tracker(store, store.load(), clipboard, lambda s: browsers.append(FakeBrowser(s)) or browsers[-1])
    tracker.startup()
    tracker.tick()
    assert all_sent(browsers) == []


def test_ignores_non_coordinates(env):
    tracker, clipboard, browsers, _ = env
    copy_and_tick(tracker, clipboard, "gg wp")
    copy_and_tick(tracker, clipboard, "https://discord.gg/whatever")
    assert all_sent(browsers) == []


def test_skips_repeat_of_same_location(env):
    tracker, clipboard, browsers, _ = env
    copy_and_tick(tracker, clipboard, CODE_A)
    copy_and_tick(tracker, clipboard, CODE_A)
    copy_and_tick(tracker, clipboard, CODE_B)
    copy_and_tick(tracker, clipboard, CODE_A)
    assert all_sent(browsers) == [CODE_A, CODE_B, CODE_A]


def test_pause_and_resume(env):
    tracker, clipboard, browsers, _ = env
    tracker.request("pause")
    tracker.tick()
    assert tracker.paused and tracker.status.state == "paused"
    copy_and_tick(tracker, clipboard, CODE_A)
    tracker.request("resume")
    tracker.tick()
    assert all_sent(browsers) == []          # copies made while paused are dropped
    copy_and_tick(tracker, clipboard, CODE_B)
    assert all_sent(browsers) == [CODE_B]


def test_reopens_map_if_window_was_closed(env):
    tracker, clipboard, browsers, _ = env
    browsers[0].open = False                 # user closed Firefox
    copy_and_tick(tracker, clipboard, CODE_A)
    assert len(browsers) == 2
    assert browsers[1].sent == [CODE_A]


def test_notices_closed_window_and_reports_it(env):
    tracker, _, browsers, _ = env
    browsers[0].open = False
    tracker._next_check = 0
    tracker.tick()
    assert tracker.browser is None
    assert tracker.status.state == "map_closed"


def test_remembers_window_position_and_map_version(env):
    tracker, _, browsers, store = env
    browsers[0].rect = {"x": 2000, "y": 40, "width": 1500, "height": 1000}
    browsers[0].url = "https://vulnona.com/game/map/#map=Gateway_v0.22.0"
    tracker._next_check = 0
    tracker.tick()
    saved = json.loads(store.path.read_text())
    assert saved["window"] == {"x": 2000, "y": 40, "width": 1500, "height": 1000}
    assert saved["map_url"].endswith("Gateway_v0.22.0")


def test_does_not_save_when_minimized(env):
    tracker, _, browsers, store = env
    browsers[0].window_rect = lambda: None
    tracker._next_check = 0
    tracker.tick()
    assert json.loads(store.path.read_text())["window"] is None


def test_start_failure_reports_error_then_recovers(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    clipboard = FakeClipboard()
    attempts = []

    def factory(s):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("Unable to find Firefox")
        return FakeBrowser(s)

    tracker = Tracker(store, store.load(), clipboard, factory)
    tracker.startup()
    assert tracker.status.state == "error"
    assert "Firefox" in tracker.status.message
    copy_and_tick(tracker, clipboard, CODE_A)
    assert tracker.browser.sent == [CODE_A]
    assert tracker.status.state == "running"


def test_failed_send_is_retried_on_next_copy(env):
    tracker, clipboard, browsers, _ = env
    original = browsers[0].send
    browsers[0].send = lambda text: (_ for _ in ()).throw(RuntimeError("Couldn't find the Location box"))
    copy_and_tick(tracker, clipboard, CODE_A)
    assert tracker.status.state == "error"
    browsers[0].send = original
    copy_and_tick(tracker, clipboard, CODE_A)  # same code again: not treated as a duplicate
    assert browsers[0].sent == [CODE_A]
    assert tracker.status.state == "running"


def test_show_and_shutdown(env):
    tracker, _, browsers, _ = env
    tracker.request("show")
    tracker.tick()
    assert browsers[0].shown == 1
    tracker.shutdown()
    assert not browsers[0].running
