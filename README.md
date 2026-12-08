# Isle Vulnona Tracker

Keeps [VulnonaMAP](https://vulnona.com/game/map/) in sync with where you are in **The Isle (Evrima)**.
Copy your location in game and the map on your second monitor jumps to it. No alt-tabbing.

It runs as a small pin icon in the Windows system tray and drives its own Firefox window.
It only reads the clipboard and never touches the game.

## Download and first run

1. Make sure **Firefox** is installed.
2. Download `IsleVulnonaTracker.exe` from the [Releases page](../../releases/latest).
3. Run it. Windows may say it "protected your PC" because the exe isn't code-signed.
   Click **More info**, then **Run anyway**.
4. A Firefox window opens on VulnonaMAP. Drag it to your second monitor and size it how you like.
   It reopens there next time.

The first launch needs an internet connection so Selenium can download geckodriver (the bridge that lets the app control Firefox).
After that it's cached.

The Firefox window uses its own profile, separate from your normal Firefox. Whatever Vulnona saves in the browser
(settings, location history) carries over between runs. The striped address bar and robot icon just mean Firefox is being driven by the app.

## Using it in game

Press **Tab** to open the status panel and click your location. The game copies it to your clipboard and the map updates.

* Only text that looks like a location code is sent, so copying links or chat messages won't move your pin.
  Vulnona's short codes like `-396,-20` (from a friend on Discord, say) work too.
* Copying the same spot twice does nothing.
* Whatever was on the clipboard when the app started is ignored.
* If you close the Firefox window, it reopens on your next copy.

## Tray icon

The pin's color shows the state: green watching, gray paused, yellow starting or map closed, red error (hover for details).

Right-click it for:

| Item | What it does |
| --- | --- |
| Last / status lines | The last location sent and what the app is doing |
| **Show map** | Brings the map window to the front (also a left-click on the icon) |
| **Pause** | Stops sending until you resume. Copies made while paused are dropped |
| **Open settings folder** | Opens the folder with `settings.json` and `tracker.log` |
| **Quit** | Closes the app and its Firefox window |

## Settings

Everything lives in `%LOCALAPPDATA%\IsleVulnonaTracker\`. Edit `settings.json` while the app is closed.

| Setting | Default | Meaning |
| --- | --- | --- |
| `map_url` | Gateway map | Page opened at launch. Updated automatically to the last map you used |
| `remember_last_map_url` | `true` | Set to `false` to always open `map_url` as written |
| `input_method` | `"events"` | How the code is entered into Vulnona. See below |
| `input_selector` | `"#current_pos"` | The Location box on the page. Only change this if Vulnona renames it |
| `search_button_selector` | `"#current_pos_submit"` | The magnifier button clicked after filling the box. `""` presses Enter instead |
| `poll_interval_seconds` | `0.25` | How often the clipboard is checked |
| `firefox_binary` | `""` | Path to `firefox.exe` if Firefox isn't found automatically |
| `window` | saved | Last window position and size. Delete it to reset |

### If the pin doesn't move

The default `input_method`, `"events"`, fills the Location box the way a paste would and clicks the magnifier
button, without taking keyboard focus away from the game. If Vulnona ever stops reacting to it, try:

* `"paste"`: pastes the real clipboard into the box, exactly like Ctrl+V by hand
* `"typing"`: types the code into the box and presses Enter

`tracker.log` in the settings folder shows every location sent and any errors.

## Building from source

Needs Python 3.11 or newer on Windows.

```
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest
python isle_vulnona_tracker.py                    # run from source
python isle_vulnona_tracker.py --self-test -      # headless Firefox check
```

Build the exe:

```
python isle_vulnona_tracker.py --write-icon build/icon.ico
pyinstaller --noconfirm --onefile --windowed --name IsleVulnonaTracker --icon build/icon.ico --collect-all selenium isle_vulnona_tracker.py
```

GitHub Actions does this on every push and runs the same Firefox self-test against the built exe.
To publish a new release, bump `__version__` at the top of `isle_vulnona_tracker.py` and push to `main`.
The build creates the `v` tag and the release with the exe attached.

## Credits

Inspired by [IsleMapUpdater](https://github.com/lumberzach/IsleMapUpdater). Maps by [VulnonaMAP](https://vulnona.com/game/map/), an unofficial fan site.
Not affiliated with Afterthought or The Isle.

## License

MIT. See [LICENSE](LICENSE).
