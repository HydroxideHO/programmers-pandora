# Programmer's Pandora

A toolkit of desktop utilities for network troubleshooting and device setup,
opened from one launcher. Runs on **Windows** and **macOS**. Built with Python
and [customtkinter](https://github.com/TomSchimansky/CustomTkinter), which is
vendored, so there's nothing extra to install.

## Tools

- **Network Scanner** - scans a subnet and lists every device found, with its
  IP, MAC, hostname, manufacturer, and any web server it runs. A **Web Page**
  column shows each web page's title, so you know what double-clicking a row
  will open. Sort by any column, search, filter to devices with web pages, and
  right-click to copy an IP or MAC.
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

Each tool has its own icon in the taskbar (Windows) or Dock (macOS), and the
launcher has a light and dark theme.

## Installing

Download the latest release from the [Releases](../../releases) page. Neither
version needs Python installed.

**Windows:** run `ProgrammersPandora-Setup.exe`. It installs to
`%LocalAppData%\Programmer's Pandora` with a Start Menu shortcut, and upgrades
an existing install in place.

**macOS:** unzip `ProgrammersPandora-mac.zip` and open
`Programmer's Pandora.app`. The app isn't notarized, so the first launch needs
**Right-click → Open**, or on newer macOS, **System Settings → Privacy &
Security → Open Anyway**.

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

Settings (the theme choice and a cache of manufacturer lookups) are saved next
to the scripts, or in `~/Library/Application Support/Programmer's Pandora` for
the installed macOS app.

## Adding a tool

The launcher lists every `.py` file in the project folder, using the first
line of its docstring as the title and the next paragraph as the description.
To add a tool:

1. Add a script to the project folder with a docstring in the same format as
   the others, and call `set_window_icon(root)` after creating its window.
2. Give it a launcher glyph in `TOOL_ICONS` in `pandora_home.py`, then run
   `python installer/make_tool_icons.py` (Windows only) to generate its
   taskbar icon in `Logo/tools/`.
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
gh workflow run build-macos.yml -f release_tag=v1.2.0
```

It builds the app, then smoke-tests it on the Mac: it checks the app's
signature, launches every tool, and saves screenshots as a build artifact.
Only if every check passes does it attach `ProgrammersPandora-mac.zip` to the
named release. Leave out `release_tag` to just build and test.

## License

MIT - see [LICENSE](LICENSE).
