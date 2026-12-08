import json

from isle_vulnona_tracker import DEFAULT_MAP_URL, Settings, SettingsStore, write_icon_file


def test_creates_defaults_when_missing(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    settings = store.load()
    assert settings == Settings()
    assert json.loads((tmp_path / "settings.json").read_text())["map_url"] == DEFAULT_MAP_URL


def test_broken_file_is_kept_and_defaults_used(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{ not json")
    settings = SettingsStore(path).load()
    assert settings == Settings()
    assert (tmp_path / "settings.json.broken").read_text() == "{ not json"
    assert json.loads(path.read_text())["input_method"] == "events"


def test_bad_values_are_replaced(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({
        "map_url": "javascript:alert(1)",
        "input_method": "telepathy",
        "poll_interval_seconds": 0,
        "window": {"x": "left"},
        "input_selector": "",
        "remember_last_map_url": "yes",
        "something_unknown": 5,
    }))
    s = SettingsStore(path).load()
    assert s.map_url == DEFAULT_MAP_URL
    assert s.input_method == "events"
    assert s.poll_interval_seconds == 0.05
    assert s.window is None
    assert s.input_selector == "#current_pos"
    assert s.remember_last_map_url is True


def test_valid_values_are_kept(tmp_path):
    path = tmp_path / "settings.json"
    window = {"x": 1920, "y": 0, "width": 1280, "height": 1040}
    path.write_text(json.dumps({"input_method": "paste", "poll_interval_seconds": 0.5, "window": window}))
    s = SettingsStore(path).load()
    assert (s.input_method, s.poll_interval_seconds, s.window) == ("paste", 0.5, window)


def test_search_button_setting(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"search_button_selector": 42}))
    assert SettingsStore(path).load().search_button_selector == "#current_pos_submit"
    path.write_text(json.dumps({"search_button_selector": ""}))   # empty = press Enter instead
    assert SettingsStore(path).load().search_button_selector == ""
    path.write_text(json.dumps({"map_url": "https://vulnona.com/game/map/"}))  # older file without the key
    assert SettingsStore(path).load().search_button_selector == "#current_pos_submit"


def test_update_merges_and_keeps_manual_edits(tmp_path):
    path = tmp_path / "settings.json"
    store = SettingsStore(path)
    store.load()
    raw = json.loads(path.read_text())
    raw["input_method"] = "typing"          # user edits the file while the app runs
    raw["note"] = "my own key"
    path.write_text(json.dumps(raw))
    store.update(window={"x": 1, "y": 2, "width": 800, "height": 600})
    after = json.loads(path.read_text())
    assert after["input_method"] == "typing"
    assert after["note"] == "my own key"
    assert after["window"] == {"x": 1, "y": 2, "width": 800, "height": 600}


def test_icon_file_is_written(tmp_path):
    from PIL import Image

    path = tmp_path / "icon.ico"
    write_icon_file(path)
    with Image.open(path) as img:
        assert img.format == "ICO"
