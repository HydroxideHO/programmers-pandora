# Programmer's Pandora

A toolkit of desktop utilities for network troubleshooting and device setup,
all in one window. Runs on **Windows** and **macOS**. Built with Python
and [customtkinter](https://github.com/TomSchimansky/CustomTkinter), which is
vendored, so there's nothing extra to install.

## Tools

- **Network Scanner** - scans a subnet and lists every device found, with its
  IP, MAC, hostname, manufacturer, open ports, and any web page it serves.
  Shows which devices are new or gone since the last scan of that subnet,
  filters by manufacturer, exports to CSV, and suggests a next step for the
  selected device (e.g. fetching an Android TV's public key).
- **IP Address Monitor** - watches an IP until it comes online, then shows its MAC.
- **MAC Address Network Monitor** - watches your subnet until a MAC address
  comes online, then shows its IP.
- **WiFi Signal Monitor** - live readout of your current WiFi connection: SSID,
  access point, signal strength, and channel.
- **WiFi Spectrum View** - chart of nearby WiFi networks by channel and signal
  strength, with 2.4 GHz, 5 GHz, and Zigbee channel markers.
- **Android TV Public Key Extractor** - reads a device's RSA public key
  (modulus and exponent) from its TLS certificate, formatted for driver
  pairing properties.

The **Home** page shows your current network (SSID, IP, gateway, signal,
channel) with a one-click scan, a card for each tool showing what it's
doing, and a list of recent activity. Tools open as pages in the same window
(Ctrl+1-6, Ctrl+0 for Home). The search box (Ctrl+K) finds a tool, or jumps
straight to IP Monitor or MAC Monitor when you paste an IP or MAC address.
Any tool can still be popped out into its own window. There's a light and
dark theme, and the sidebar shows whether a newer release is on GitHub.

## Installing

Download the latest release from the [Releases](../../releases) page. Neither
version needs Python installed.

**Windows:** run `ProgrammersPandora-Setup.exe`. It installs to
`%LocalAppData%\Programmer's Pandora` with a Start Menu shortcut, and upgrades
an existing install in place.

**macOS:** unzip `ProgrammersPandora-mac.zip` and drag
`Programmer's Pandora.app` into **Applications**. The app isn't notarized by
Apple, so macOS blocks the first launch. The quickest fix is to paste this
into **Terminal** once (it removes the "downloaded from the internet" flag
macOS checks):

```
xattr -dr com.apple.quarantine "/Applications/Programmer's Pandora.app"
```

Then open the app as normal. This also fixes a "damaged and can't be opened"
message. Or, without Terminal: open the app once, then go to **System Settings
→ Privacy & Security** and click **Open Anyway** (on older macOS,
**Right-click → Open** works instead).

### macOS differences

macOS exposes less WiFi information than Windows, so two tools do less there:

- **WiFi Signal Monitor** can't show the access point's MAC (BSSID).
- **WiFi Spectrum View** reads macOS's built-in WiFi report, which shows the
  networks from macOS's most recent scan rather than scanning on demand. Newer
  macOS may hide network names; channels and signal strength still chart.

The macOS build is tested automatically on a real Mac (GitHub's hosted
runner), but that machine has no WiFi hardware. The WiFi tools haven't been
checked on a Mac with WiFi yet, so reports are welcome.

## Running from source

Requires Python 3.9 or newer, with `tkinter`. The standard installers from
[python.org](https://www.python.org/downloads/) include it on both platforms;
Homebrew Python on macOS needs `brew install python-tk`.

```
python pandora_home.py
```

Settings and history (the theme choice, a cache of manufacturer lookups,
scan history and recent activity) are saved next to the scripts, or in `~/Library/Application Support/Programmer's Pandora` for
the installed macOS app.

## Adding a tool

The launcher lists every `.py` file in the project folder, using the first
line of its docstring as the title and the next paragraph as the description,
and builds the tool's page from the class whose name ends in `App`. To add a
tool:

1. Add a script to the project folder with a docstring in the same format as
   the others. Its `...App(root)` class builds the page inside `root`, using
   the shared pieces in `pandora_ui.py` (`page_header`, `card`, buttons,
   icons). End the script with `ui.run_standalone(YourApp)` so it also runs
   on its own. Optionally give the class `status_summary()` (the status
   shown on its Home card), `prefill(**options)` (so other tools can open it
   with values filled in), and `search_var` (filled by the top search box).
2. Give it a name, icon, group and blurb in `TOOL_META` in `pandora_home.py`,
   then run `python installer/make_tool_icons.py` (Windows, needs Pillow) to
   regenerate `Logo/ui/icons.json` and its taskbar icon in `Logo/tools/`.
   New line icons are drawn in that script too.
3. Add it to `SCRIPTS` in both `installer/ProgrammersPandora.spec` and
   `installer/ProgrammersPandora-mac.spec` so the installers include it.

## Building the installers

**Windows** - needs Python with PyInstaller (`pip install pyinstaller`) and
[Inno Setup](https://jrsoftware.org/isinfo.php):

```
installer\build.bat
```

The result is `installer\Output\ProgrammersPandora-Setup.exe`.

**macOS** - PyInstaller can only build a Mac app on a Mac, so this runs on
GitHub Actions. Start the **Build macOS Release** workflow from the Actions
tab, or with the GitHub CLI:

```
gh workflow run build-macos.yml -f release_tag=v1.3.2
```

It builds the app, then smoke-tests it on the Mac: it checks the app's
signature, launches every tool, and saves screenshots as a build artifact.
Only if every check passes does it attach `ProgrammersPandora-mac.zip` to the
named release. Leave out `release_tag` to just build and test.

## License

MIT - see [LICENSE](LICENSE).
