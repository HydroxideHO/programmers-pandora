"""
Shared theme for Programmer's Pandora
--------------------------------------
Common look-and-feel setup for the launcher and all tool scripts: wires up
the vendored customtkinter package (see vendor/) and exposes one shared
color palette and font helper so every window in this folder looks like
part of the same app.

Import `ctk` from here instead of importing customtkinter directly, so the
vendor path is guaranteed to be set up first:

    from pandora_theme import ctk, palette, font, set_window_icon

Call `set_window_icon(root)` right after creating each script's root window
to pick up that tool's own icon from Logo/tools/ (falling back to the main
Pandora icon) - .ico on Windows, .png on macOS (Tk's .ico support is
Windows-only). On Windows it also gives each tool its own taskbar button.

Also exposes IS_WINDOWS/IS_MAC and SUBPROCESS_FLAGS (spread into any
subprocess.run()/Popen() call that shells out to things like ping/arp/netsh,
since the flag that suppresses a console flash only exists on Windows) so
each tool script can branch on platform without re-detecting it itself.

Light/dark mode: `palette` points at whichever of light_palette/dark_palette
matches the saved preference (theme_pref.json) at the time this module is
imported. The launcher (pandora_home.py) switches it with set_theme_mode()
and then restarts itself, since every widget bakes its colors in when built.
"""

import json
import os
import subprocess
import sys
import tkinter as tk

IS_WINDOWS = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

# subprocess.CREATE_NO_WINDOW only exists on Windows (it suppresses the
# console flash from shelling out to things like netsh/arp/ping). Spread
# this into subprocess.run()/Popen() calls instead of passing creationflags
# directly, so the same call site works on both platforms:
#     subprocess.run([...], **SUBPROCESS_FLAGS)
SUBPROCESS_FLAGS = {"creationflags": subprocess.CREATE_NO_WINDOW} if IS_WINDOWS else {}

# Three directories, which only differ in a frozen macOS .app:
#   APP_DIR      - where the compiled executables live (the launcher starts
#                  sibling tools from here).
#   RESOURCE_DIR - where bundled read-only files live (Logo/, the tool .py
#                  sources the launcher reads titles from).
#   STATE_DIR    - where runtime-written files go (theme_pref.json,
#                  vendor_cache.json).
# In a frozen .app, PyInstaller puts executables in Contents/MacOS/ but moves
# every spec `datas` file to Contents/Resources/. The bundle is also code
# signed, so writing into it at runtime would break its signature (and
# fails outright when macOS runs a downloaded app from a read-only
# translocated copy) - state goes to ~/Library/Application Support instead.
# On Windows and when running from source, all three are the same folder.
# (When frozen, __file__ points inside PyInstaller's extraction dir, not next
# to the executable, hence sys.executable.)
_FROZEN = getattr(sys, "frozen", False)
if _FROZEN:
    APP_DIR = os.path.dirname(sys.executable)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))

if _FROZEN and IS_MAC:
    RESOURCE_DIR = os.path.abspath(os.path.join(APP_DIR, "..", "Resources"))
    STATE_DIR = os.path.join(os.path.expanduser("~"), "Library", "Application Support", "Programmer's Pandora")
    os.makedirs(STATE_DIR, exist_ok=True)
else:
    RESOURCE_DIR = APP_DIR
    STATE_DIR = APP_DIR

VENDOR_DIR = os.path.join(APP_DIR, "vendor")
if os.path.isdir(VENDOR_DIR) and VENDOR_DIR not in sys.path:
    sys.path.insert(0, VENDOR_DIR)

import customtkinter as ctk  # noqa: E402  (must follow the sys.path insert)

ICON_ICO_PATH = os.path.join(RESOURCE_DIR, "Logo", "pandora.ico")
ICON_PNG_PATH = os.path.join(RESOURCE_DIR, "Logo", "pandora_512.png")
THEME_PREF_FILE = os.path.join(STATE_DIR, "theme_pref.json")


def current_tool() -> str:
    """The running tool's name, from its script or compiled executable name
    (e.g. "network_scanner"). The macOS build names the launcher
    "_pandora_home" so it sorts first in the bundle - hence the lstrip."""
    return os.path.splitext(os.path.basename(sys.argv[0]))[0].lstrip("_")


def _tool_icon(tool: str, extension: str, fallback: str) -> str:
    path = os.path.join(RESOURCE_DIR, "Logo", "tools", f"{tool}.{extension}")
    return path if os.path.isfile(path) else fallback


def set_window_icon(window, tool: str = None):
    """Applies the tool's own icon (Logo/tools/<tool>.*), falling back to the
    main Pandora icon - the launcher has no per-tool icon, so it gets that."""
    tool = tool or current_tool()

    # Tk's iconbitmap() only understands .ico on Windows (and is a no-op/
    # error on macOS, which wants a real image via iconphoto() instead).
    if IS_WINDOWS:
        # Without its own AppUserModelID, Windows groups taskbar buttons by
        # executable - and from source every tool is python.exe, so they'd
        # all stack under one Python icon instead of showing their own.
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(f"HydroxideHO.ProgrammersPandora.{tool}")
        except (AttributeError, OSError):
            pass
        icon_path = _tool_icon(tool, "ico", ICON_ICO_PATH)
        if os.path.isfile(icon_path):
            try:
                window.iconbitmap(icon_path)
            except tk.TclError:
                pass
        return

    icon_path = _tool_icon(tool, "png", ICON_PNG_PATH)
    if os.path.isfile(icon_path):
        try:
            photo = tk.PhotoImage(file=icon_path)
            window.iconphoto(True, photo)  # on macOS this sets the Dock icon too
            window._icon_photo_ref = photo  # keep a reference - Tk drops the icon if this is garbage collected
        except tk.TclError:
            pass


ctk.set_default_color_theme("blue")

APP_VERSION = "1.2.0"  # keep in step with installer/ProgrammersPandora.iss and the macOS spec
FONT_FAMILY = "Helvetica Neue" if IS_MAC else "Segoe UI"
MONO_CANDIDATES = ("SF Mono", "Menlo") if IS_MAC else ("Cascadia Mono", "Consolas")


# Deep indigo surfaces with an amber accent and a violet secondary - the
# Pandora logo's colors. Text comes in four strengths: text (headings and
# values), text_soft (nav items), text_muted (body copy) and text_faint
# (labels, hints). accent_soft/secondary_soft are the tinted backgrounds
# behind amber/violet icons and badges; on_accent is text on an amber fill.
class light_palette:
    titlebar = "#E4DFFB"
    sidebar = "#E9E5FC"
    bg = "#F3F1FF"
    surface = "#FFFFFF"
    surface_alt = "#ECE8FF"
    border = "#D6D0F5"
    divider = "#E6E2FA"
    accent = "#F4A93C"
    accent_hover = "#E39A2E"
    accent_text = "#B8720E"
    accent_soft = "#FDEFD9"
    on_accent = "#2A1D07"
    secondary = "#5B4FBF"
    secondary_soft = "#E7E3FC"
    text = "#1F1B33"
    text_soft = "#37314F"
    text_muted = "#5E5878"
    text_faint = "#8A84A6"
    dot_idle = "#B9B2D8"
    success = "#2F9E64"
    danger = "#D14343"
    # Kept for tools that predate the names above.
    accent_secondary = secondary
    accent_secondary_hover = "#4D43A2"


class dark_palette:
    titlebar = "#16112C"
    sidebar = "#1A1433"
    bg = "#211A3D"
    surface = "#2E2551"
    surface_alt = "#3B3067"
    border = "#4E4180"
    divider = "#40366D"
    accent = "#F4A93C"
    accent_hover = "#DC942C"
    accent_text = "#F4A93C"
    accent_soft = "#4E3A4D"
    on_accent = "#1E1638"
    secondary = "#8C7EF0"
    secondary_soft = "#3F346D"
    text = "#F2EFFF"
    text_soft = "#D6CFF2"
    text_muted = "#B4A9DC"
    text_faint = "#8A7FB8"
    dot_idle = "#6E64A0"
    success = "#4FBE8B"
    danger = "#E5695F"
    accent_secondary = secondary
    accent_secondary_hover = "#7568D6"


def _load_theme_mode() -> str:
    try:
        with open(THEME_PREF_FILE, "r", encoding="utf-8") as f:
            mode = json.load(f).get("mode", "dark")
    except (OSError, ValueError):
        mode = "dark"
    return mode if mode in ("light", "dark") else "dark"


def _apply_widget_theme() -> None:
    """Points customtkinter's built-in defaults at our palettes, so any
    widget a tool creates without explicit colors (plain CTkEntry,
    progress-bar troughs, scrollbars, dropdowns...) still matches instead of
    falling back to the stock blue/gray theme. Every theme value is a
    [light, dark] pair, read when each widget is created."""
    theme = ctk.ThemeManager.theme
    lp, dp = light_palette, dark_palette

    def pair(attr):
        return [getattr(lp, attr), getattr(dp, attr)]

    updates = {
        "CTk": {"fg_color": pair("bg")},
        "CTkToplevel": {"fg_color": pair("bg")},
        "CTkFrame": {
            "corner_radius": 14, "fg_color": pair("surface"), "top_fg_color": pair("surface_alt"),
            "border_color": pair("border"),
        },
        "CTkButton": {
            "corner_radius": 10, "fg_color": pair("accent"), "hover_color": pair("accent_hover"),
            "border_color": pair("border"), "text_color": pair("on_accent"),
            "text_color_disabled": pair("text_faint"),
        },
        "CTkLabel": {"text_color": pair("text")},
        "CTkEntry": {
            "corner_radius": 10, "border_width": 1, "fg_color": pair("surface_alt"),
            "border_color": pair("border"), "text_color": pair("text"),
            "placeholder_text_color": pair("text_muted"),
        },
        "CTkCheckBox": {
            "corner_radius": 6, "border_width": 2, "fg_color": pair("accent"), "border_color": pair("border"),
            "hover_color": pair("accent_hover"), "checkmark_color": pair("on_accent"),
            "text_color": pair("text"), "text_color_disabled": pair("text_muted"),
        },
        "CTkSwitch": {
            "fg_color": pair("border"), "progress_color": pair("accent"),
            "button_color": pair("text"), "button_hover_color": pair("text"),
            "text_color": pair("text"), "text_color_disabled": pair("text_muted"),
        },
        "CTkProgressBar": {"fg_color": pair("surface_alt"), "progress_color": pair("accent")},
        "CTkOptionMenu": {
            "corner_radius": 10, "fg_color": pair("surface_alt"), "button_color": pair("surface_alt"),
            "button_hover_color": pair("border"), "text_color": pair("text"),
            "text_color_disabled": pair("text_muted"),
        },
        "CTkComboBox": {
            "corner_radius": 10, "border_width": 1, "fg_color": pair("surface_alt"),
            "border_color": pair("border"), "button_color": pair("border"),
            "button_hover_color": pair("text_muted"), "text_color": pair("text"),
            "text_color_disabled": pair("text_muted"),
        },
        "CTkScrollbar": {"button_color": pair("border"), "button_hover_color": pair("text_faint")},
        "CTkSegmentedButton": {
            "corner_radius": 10, "border_width": 3, "fg_color": pair("surface_alt"),
            "selected_color": pair("surface"), "selected_hover_color": pair("surface"),
            "unselected_color": pair("surface_alt"), "unselected_hover_color": pair("border"),
            "text_color": pair("text"), "text_color_disabled": pair("text_muted"),
        },
        "CTkTextbox": {
            "corner_radius": 10, "fg_color": pair("surface_alt"), "border_color": pair("border"),
            "text_color": pair("text"), "scrollbar_button_color": pair("border"),
            "scrollbar_button_hover_color": pair("text_muted"),
        },
        "CTkScrollableFrame": {"label_fg_color": pair("surface_alt")},
        "DropdownMenu": {"fg_color": pair("surface_alt"), "hover_color": pair("border"), "text_color": pair("text")},
    }
    for widget, values in updates.items():
        theme.setdefault(widget, {}).update(values)


_apply_widget_theme()


def _save_theme_mode(mode: str) -> None:
    try:
        with open(THEME_PREF_FILE, "w", encoding="utf-8") as f:
            json.dump({"mode": mode}, f)
    except OSError:
        pass


THEME_MODE = _load_theme_mode()
palette = light_palette if THEME_MODE == "light" else dark_palette
ctk.set_appearance_mode(THEME_MODE)


def set_theme_mode(mode: str) -> None:
    """Switch the active palette for this process and persist the choice.

    Only updates this module's own `palette`/THEME_MODE globals - callers
    that did `from pandora_theme import palette` keep their own binding to
    the class object that was active at their import time, so live re-theme
    only works for code that reads `pandora_theme.palette` dynamically
    (see pandora_home.py).
    """
    global THEME_MODE, palette
    if mode not in ("light", "dark"):
        return
    THEME_MODE = mode
    palette = light_palette if mode == "light" else dark_palette
    ctk.set_appearance_mode(mode)
    _save_theme_mode(mode)


def font(size=13, weight="normal"):
    return ctk.CTkFont(family=FONT_FAMILY, size=size, weight=weight)


def style_title_bar(window) -> None:
    """On Windows 11, colors the native title bar (and its text) to match
    the app instead of the default white/gray strip. No-op elsewhere, and on
    Windows 10, which ignores these attributes."""
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        for attribute, color in ((35, palette.titlebar), (36, palette.text_muted)):  # DWMWA_CAPTION/TEXT_COLOR
            rgb = color.lstrip("#")
            colorref = ctypes.c_int(int(rgb[4:6] + rgb[2:4] + rgb[0:2], 16))  # COLORREF is 0x00BBGGRR
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(colorref), ctypes.sizeof(colorref))
    except (AttributeError, OSError, tk.TclError):
        pass


_mono_family = None


def mono_font(size=13, weight="normal"):
    """Monospace font for IPs, MACs and other values that read best aligned."""
    global _mono_family
    if _mono_family is None:
        import tkinter.font as tkfont
        try:
            installed = set(tkfont.families())
        except tk.TclError:
            installed = set()
        _mono_family = next((f for f in MONO_CANDIDATES if f in installed), "Courier")
    return ctk.CTkFont(family=_mono_family, size=size, weight=weight)
