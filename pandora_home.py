"""
Programmer's Pandora - Home
----------------------------
The app's one window: a sidebar listing every tool in this folder, a top bar
(search, current network, theme), and a content area where the selected tool
runs.

How it works:
- Scans this directory for top-level .py files (skipping itself and the
  shared pandora_theme/pandora_ui modules) and reads each one's docstring
  for its title and description.
- Opening a tool imports its module and builds its app class (the class
  whose name ends in "App") inside this window instead of a new one, so
  there's only ever one window to manage. Tools are built the first time
  they're opened and then kept alive: switching away from a monitor leaves
  it running, and its home card shows what it's doing.
- The home page shows the network this PC is on right now (refreshed in the
  background), each tool's status, and recent activity across tools.
- Each tool script still runs standalone too (`python ip_monitor.py`), and
  a tool card's pop-out button opens it that way.

Uses the vendored customtkinter package in vendor/ for its UI, plus the
rest of the Python standard library.
"""

import ast
import importlib
import ipaddress
import json
import os
import re
import subprocess
import sys
import threading
import time
import queue
import tkinter as tk
import traceback
import urllib.request
import webbrowser

from tkinter import messagebox
import pandora_theme
import pandora_ui as ui
from pandora_theme import ctk, font, mono_font, set_window_icon, style_title_bar, SUBPROCESS_FLAGS

import network_scanner
import wifi_monitor

ROOT_DIR = pandora_theme.APP_DIR  # the working dir (and, frozen, where the executable lives)
SOURCE_DIR = pandora_theme.RESOURCE_DIR  # the .py files titles/descriptions are read from
BRAND_DIR = os.path.join(SOURCE_DIR, "Logo", "ui")
FROZEN = getattr(sys, "frozen", False)
EXCLUDED_FILES = {"pandora_theme.py", "pandora_home.py", "pandora_ui.py"}

# The layout is designed at 1280x800 (logical pixels); on screens with less
# room than that, everything is scaled down together to fit (fit_to_screen).
WINDOW_SIZE = (1280, 800)
MIN_WINDOW_SIZE = (1040, 660)
SIDEBAR_WIDTH = 240
HOME_COLUMNS = 3
STATUS_POLL_MS = 1000
NETWORK_POLL_SECONDS = 10
RECENT_ROWS = 3
MOD = "Command" if pandora_theme.IS_MAC else "Control"
MOD_LABEL = "⌘" if pandora_theme.IS_MAC else "Ctrl "
RELEASES_API = "https://api.github.com/repos/HydroxideHO/programmers-pandora/releases/latest"
RELEASES_PAGE = "https://github.com/HydroxideHO/programmers-pandora/releases"

# Per-tool presentation, in sidebar order: `icon` is its line icon (see
# installer/make_tool_icons.py), `group` its sidebar section, `name` the
# short label and `blurb` the home-card description. A tool script missing
# from here still shows up, under "More", with defaults.
TOOL_META = {
    "network_scanner.py": {
        "name": "Network Scanner", "icon": "search", "group": "Discover",
        "blurb": "Every device on a subnet with IP, MAC, hostname, manufacturer and web page.",
    },
    "ip_monitor.py": {
        "name": "IP Monitor", "icon": "target", "group": "Discover",
        "blurb": "Wait for an IP to come online, then see the MAC behind it.",
    },
    "mac_monitor.py": {
        "name": "MAC Monitor", "icon": "tag", "group": "Discover",
        "blurb": "Wait for a MAC to join your subnet, then see the IP it was given.",
    },
    "wifi_monitor.py": {
        "name": "WiFi Signal", "icon": "signal", "group": "Wireless",
        "blurb": "Live SSID, access point, signal strength and channel readout.",
    },
    "wifi_spectrum_view.py": {
        "name": "WiFi Spectrum", "icon": "spectrum", "group": "Wireless",
        "blurb": "Nearby networks by channel, with 2.4 GHz, 5 GHz and Zigbee markers.",
    },
    "androidtv_pubkey.py": {
        "name": "Android TV Key", "icon": "key", "group": "Pairing",
        "blurb": "Pull a device's RSA public key from its TLS cert, ready for driver pairing.",
    },
}
GROUPS = ("Discover", "Wireless", "Pairing", "More")
DEFAULT_META = {"icon": "monitor", "group": "More"}

IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(?:[:-]?[0-9A-Fa-f]{2}){5}$")


def parse_script_info(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            source = f.read()
        docstring = ast.get_docstring(ast.parse(source))
    except (SyntaxError, OSError):
        docstring = None

    name = os.path.splitext(os.path.basename(path))[0]
    if not docstring:
        return name, ""

    lines = [line.strip() for line in docstring.strip().splitlines()]
    title = lines[0] if lines else name

    idx = 1
    while idx < len(lines) and lines[idx] and set(lines[idx]) <= {"-"}:
        idx += 1
    while idx < len(lines) and not lines[idx]:
        idx += 1

    desc_lines = []
    for line in lines[idx:]:
        if not line:
            break
        desc_lines.append(line)

    return title, " ".join(desc_lines)


def shorten(text: str, limit: int = 100) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(",.;:-") + "…"


def discover_tools():
    order = list(TOOL_META)
    files = [
        entry for entry in os.listdir(SOURCE_DIR)
        if entry.endswith(".py") and entry not in EXCLUDED_FILES and os.path.isfile(os.path.join(SOURCE_DIR, entry))
    ]
    files.sort(key=lambda f: (order.index(f) if f in order else len(order), f))

    tools = []
    for index, entry in enumerate(files):
        title, description = parse_script_info(os.path.join(SOURCE_DIR, entry))
        meta = {**DEFAULT_META, **TOOL_META.get(entry, {})}
        tools.append({
            "file": entry,
            "module": os.path.splitext(entry)[0],
            "title": title,
            "name": meta.get("name", title),
            "icon": meta["icon"],
            "group": meta["group"],
            "blurb": meta.get("blurb") or shorten(description),
            "shortcut": index + 1 if index < 9 else None,
        })
    return tools


def short_adapter_name(name: str) -> str:
    """'Wireless LAN adapter Wi-Fi' -> 'Wi-Fi' (Windows' ipconfig headers)."""
    return re.sub(r"^(?:Wireless LAN|Ethernet|Unknown) adapter\s+", "", name)


def signal_quality(dbm) -> str:
    if dbm is None:
        return ""
    return "Excellent" if dbm >= -50 else "Good" if dbm >= -60 else "Fair" if dbm >= -70 else "Weak"


def read_network_state() -> dict:
    """Snapshot of this PC's networks - runs off the UI thread, since it
    shells out to ipconfig/netsh (or ifconfig/system_profiler)."""
    try:
        adapters = [a for a in network_scanner.get_adapters() if not network_scanner.unscannable_reason(a)]
    except Exception:  # never let a parsing hiccup take down the poller
        adapters = []
    try:
        wlan = wifi_monitor.get_wlan_status()
    except Exception:
        wlan = {}
    if not (wlan.get("state") and "connected" in wlan["state"].lower() and "disconnected" not in wlan["state"].lower()):
        wlan = {}
    return {"adapters": adapters, "wlan": wlan}


class ToolHost(ctk.CTkFrame):
    """Stands in for a tool's top-level window so its app class can build
    into a page of this one unchanged. Window-only calls (title, size) are
    accepted and ignored."""

    def __init__(self, master, **kwargs):
        super().__init__(master, corner_radius=0, **kwargs)

    def title(self, text=None):
        pass

    def geometry(self, spec=None):
        pass

    def resizable(self, width=None, height=None):
        pass

    def minsize(self, *args):
        pass

    def protocol(self, *args):
        pass


class ToolPage:
    def __init__(self, tool: dict):
        self.tool = tool
        self.frame = None
        self.app = None
        self.pending_options = {}

    def is_busy(self) -> bool:
        """Whether one of the tool's own worker threads is running."""
        if self.app is None:
            return False
        for thread in threading.enumerate():
            target = getattr(thread, "_target", None)
            if getattr(target, "__self__", None) is self.app and thread.is_alive():
                return True
        return False


class PandoraHome:
    def __init__(self, root: ctk.CTk):
        self.root = root
        self.palette = pandora_theme.palette
        self.tools = discover_tools()
        self.pages = {tool["file"]: ToolPage(tool) for tool in self.tools}
        self.nav_items = {}
        self.home_cards = {}
        self.current = None
        self.network_state = {"adapters": [], "wlan": {}}
        self.network_loaded = False
        self.network_queue = queue.Queue()
        self.network_choice = None  # IP of the adapter picked in the top bar, if any
        self.update_note = None

        ui.settle_stale_activity()
        ui.set_tool_opener(self.open_tool_with)
        ui.add_activity_listener(lambda: self.root.after(0, self.refresh_recent))

        root.title("Programmer's Pandora")
        root.configure(fg_color=self.palette.bg)
        self.fit_to_screen()

        self.build_shell()
        self.show_home()
        self.bind_shortcuts()
        self.root.after(STATUS_POLL_MS, self.poll_status)
        threading.Thread(target=self.network_poller, daemon=True).start()
        threading.Thread(target=self.check_for_update, daemon=True).start()

    # --- layout ---

    def work_area(self):
        """The screen area not taken by the taskbar/Dock, in Tk pixels."""
        if pandora_theme.IS_WINDOWS:
            try:
                import ctypes
                import ctypes.wintypes
                rect = ctypes.wintypes.RECT()
                if ctypes.windll.user32.SystemParametersInfoW(0x30, 0, ctypes.byref(rect), 0):  # SPI_GETWORKAREA
                    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
            except (AttributeError, OSError):
                pass
        top = 25 if pandora_theme.IS_MAC else 0  # menu bar
        return 0, top, self.root.winfo_screenwidth(), self.root.winfo_screenheight() - top - 70

    def fit_to_screen(self):
        """Opens at the designed size, scaling the whole UI down (never up)
        when the screen has less room than that, then centers the window."""
        self.root.update_idletasks()
        left, top, avail_w, avail_h = self.work_area()
        dpi = ctk.ScalingTracker.get_window_scaling(self.root)
        title_bar = 32 * dpi
        factor = min(1.0, avail_w * 0.97 / (WINDOW_SIZE[0] * dpi), (avail_h - title_bar) * 0.97 / (WINDOW_SIZE[1] * dpi))
        if factor < 1.0:
            ctk.set_widget_scaling(factor)
            ctk.set_window_scaling(factor)
        scale = dpi * factor
        self.root.minsize(min(MIN_WINDOW_SIZE[0], WINDOW_SIZE[0]), min(MIN_WINDOW_SIZE[1], WINDOW_SIZE[1]))
        x = left + int((avail_w - WINDOW_SIZE[0] * scale) / 2)
        y = top + max(0, int((avail_h - title_bar - WINDOW_SIZE[1] * scale) / 2))
        self.root.geometry(f"{WINDOW_SIZE[0]}x{WINDOW_SIZE[1]}+{x}+{y}")

    def build_shell(self):
        p = self.palette
        self.root.grid_columnconfigure(1, weight=1)
        self.root.grid_rowconfigure(0, weight=1)

        self.build_sidebar()

        main = ctk.CTkFrame(self.root, fg_color=p.bg, corner_radius=0)
        main.grid(row=0, column=1, sticky="nsew")
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(1, weight=1)
        self.build_top_bar(main)

        self.content = ctk.CTkFrame(main, fg_color=p.bg, corner_radius=0)
        self.content.grid(row=1, column=0, sticky="nsew")
        self.build_home()

        self.loading = ctk.CTkFrame(self.content, fg_color=p.bg, corner_radius=0)
        self.loading_label = ctk.CTkLabel(self.loading, text="", font=font(14), text_color=p.text_muted)
        self.loading_label.place(relx=0.5, rely=0.4, anchor="center")

    # sidebar

    def build_sidebar(self):
        p = self.palette
        sidebar = ctk.CTkFrame(self.root, fg_color=p.sidebar, corner_radius=0, width=SIDEBAR_WIDTH)
        sidebar.grid(row=0, column=0, sticky="nsw")
        sidebar.pack_propagate(False)

        brand = ctk.CTkFrame(sidebar, fg_color="transparent")
        brand.pack(fill="x", padx=17, pady=(18, 24))
        logo = self.brand_image(38)
        if logo is not None:
            tk.Label(brand, image=logo, bg=p.sidebar, bd=0).pack(side="left", padx=(0, 10))
        words = ctk.CTkFrame(brand, fg_color="transparent")
        words.pack(side="left")
        ctk.CTkLabel(words, text="Programmer's Pandora", font=font(13, "bold"), text_color=p.text,
                     height=18, anchor="w").pack(anchor="w")
        ctk.CTkLabel(words, text="Network toolkit for integrators", font=font(11), text_color=p.text_muted,
                     height=15, anchor="w").pack(anchor="w")

        self.nav_items["home"] = self.make_nav_item(sidebar, "Home", "home", self.show_home)

        for group in GROUPS:
            members = [t for t in self.tools if t["group"] == group]
            if not members:
                continue
            ctk.CTkLabel(
                sidebar, text=ui.spaced(group), font=font(10, "bold"), text_color=p.text_faint, height=14, anchor="w"
            ).pack(anchor="w", padx=25, pady=(14, 6))
            for tool in members:
                self.nav_items[tool["file"]] = self.make_nav_item(
                    sidebar, tool["name"], tool["icon"], lambda t=tool: self.show_tool(t["file"])
                )

        footer = ctk.CTkFrame(sidebar, fg_color="transparent")
        footer.pack(side="bottom", fill="x", padx=15, pady=(0, 16))
        self.build_theme_toggle(footer)
        version_row = ctk.CTkFrame(footer, fg_color="transparent")
        version_row.pack(fill="x", padx=6, pady=(12, 0))
        self.version_dot = ctk.CTkLabel(version_row, text="●", font=font(10), text_color=p.dot_idle, width=10, height=14)
        self.version_dot.pack(side="left")
        self.version_label = ctk.CTkLabel(
            version_row, text=f"v{pandora_theme.APP_VERSION}", font=font(12), text_color=p.text_faint, height=14
        )
        self.version_label.pack(side="left", padx=(6, 0))

    def brand_image(self, logical_px):
        """The Pandora logo at the size closest to logical_px at this
        display's scaling (pre-rendered by installer/make_tool_icons.py)."""
        target = round(logical_px * ui.scaling(self.root))
        sizes = []
        if os.path.isdir(BRAND_DIR):
            for entry in os.listdir(BRAND_DIR):
                match = re.match(r"^brand_(\d+)\.png$", entry)
                if match:
                    sizes.append(int(match.group(1)))
        if not sizes:
            return None
        px = min(sizes, key=lambda s: (abs(s - target), -s))
        try:
            image = tk.PhotoImage(master=self.root, file=os.path.join(BRAND_DIR, f"brand_{px}.png"))
        except tk.TclError:
            return None
        self._brand_ref = image
        return image

    def make_nav_item(self, parent, label, icon_name, command):
        p = self.palette
        item = ctk.CTkFrame(parent, fg_color=p.sidebar, corner_radius=8, height=36)
        item.pack(fill="x", padx=11, pady=2)
        item.pack_propagate(False)

        bar = ctk.CTkFrame(item, fg_color=p.sidebar, corner_radius=2, width=3, height=20)
        bar.place(x=0, rely=0.5, anchor="w")
        icon = ui.icon_label(item, icon_name, p.text_muted, 19, p.sidebar)
        icon.place(x=14, rely=0.5, anchor="w")
        text = ctk.CTkLabel(item, text=label, font=font(14), text_color=p.text_soft, anchor="w", height=20)
        text.place(x=44, rely=0.5, anchor="w")
        dot = ctk.CTkLabel(item, text="", font=font(9), width=12, height=12, text_color=p.success)
        dot.place(relx=1.0, x=-10, rely=0.5, anchor="e")

        state = {"selected": False, "hover": False}

        def paint():
            selected = state["selected"]
            bg = p.surface_alt if selected else (p.surface if state["hover"] else p.sidebar)
            ui.set_surface(item, bg)
            bar.configure(fg_color=p.accent if selected else bg)
            ui.set_icon(icon, icon_name, p.accent_text if selected else p.text_muted, 19)
            text.configure(
                text_color=p.text if selected else p.text_soft,
                font=font(14, "bold") if selected else font(14),
            )

        def set_hover(value):
            if state["hover"] != value:
                state["hover"] = value
                paint()

        for widget in (item, text, dot, icon, bar):
            widget.configure(cursor="hand2")
            widget.bind("<Button-1>", lambda _e: command())
            widget.bind("<Enter>", lambda _e: set_hover(True), add="+")
            widget.bind("<Leave>", lambda _e: set_hover(False), add="+")

        def set_selected(value):
            if state["selected"] != value:
                state["selected"] = value
                paint()

        return {"set_selected": set_selected, "dot": dot}

    def build_theme_toggle(self, parent):
        p = self.palette
        holder = ctk.CTkFrame(parent, fg_color=p.surface, corner_radius=10, height=36)
        holder.pack(fill="x")
        holder.grid_propagate(False)
        holder.grid_columnconfigure((0, 1), weight=1, uniform="theme")
        holder.grid_rowconfigure(0, weight=1)
        for col, (mode, label, icon_name) in enumerate((("light", "Light", "sun"), ("dark", "Dark", "moon"))):
            selected = pandora_theme.THEME_MODE == mode
            ctk.CTkButton(
                holder, text=label, compound="left", height=28, corner_radius=8,
                image=ui.icon(icon_name, p.accent_text if selected else p.text_muted, 15, holder),
                font=font(13, "bold") if selected else font(13),
                fg_color=p.surface_alt if selected else p.surface,
                hover_color=p.surface_alt, text_color=p.text if selected else p.text_muted,
                command=lambda m=mode: self.set_theme(m),
            ).grid(row=0, column=col, sticky="ew", padx=4, pady=4)

    # top bar

    def build_top_bar(self, parent):
        p = self.palette
        bar = ctk.CTkFrame(parent, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", padx=32, pady=(16, 0))
        bar.grid_columnconfigure(0, weight=11)
        bar.grid_columnconfigure(1, weight=4)

        search = ctk.CTkFrame(bar, fg_color=p.surface, corner_radius=10, border_width=1, border_color=p.border, height=40)
        search.grid(row=0, column=0, sticky="ew")
        search.pack_propagate(False)
        ui.icon_label(search, "search", p.text_muted, 17, p.surface).pack(side="left", padx=(15, 9))
        kbd = ctk.CTkLabel(search, text="⌘K" if pandora_theme.IS_MAC else "Ctrl K",
                           font=font(11, "bold"), fg_color=p.surface_alt, text_color=p.text_muted,
                           corner_radius=5, height=20, padx=5)
        kbd.pack(side="right", padx=(8, 11))
        self.search_entry = ctk.CTkEntry(
            search, font=font(14), border_width=0, fg_color=p.surface, text_color=p.text,
            placeholder_text_color=p.text_faint, height=30,
        )
        self.search_entry.pack(side="left", fill="x", expand=True)
        self.search_entry.bind("<KeyRelease>", self.on_search_typed)
        self.search_entry.bind("<Return>", self.on_search_submit)
        self.search_entry.bind("<Escape>", lambda _e: self.clear_search())

        right = ctk.CTkFrame(bar, fg_color="transparent")
        right.grid(row=0, column=2, sticky="e", padx=(16, 0))

        pill = ctk.CTkFrame(right, fg_color=p.surface, corner_radius=20, border_width=1, border_color=p.border, height=40)
        pill.pack(side="left")
        self.net_dot = ctk.CTkLabel(pill, text="●", font=font(14), text_color=p.dot_idle, width=14, height=18)
        self.net_dot.pack(side="left", padx=(14, 8))
        self.net_icon = ui.icon_label(pill, "signal", p.text, 17, p.surface)
        self.net_icon.pack(side="left", padx=(0, 9))
        self.net_name = ctk.CTkLabel(pill, text="Checking network…", font=font(14, "bold"), text_color=p.text, height=20)
        self.net_name.pack(side="left")
        self.net_address = ctk.CTkLabel(pill, text="", font=mono_font(13), text_color=p.text_muted, height=20)
        self.net_address.pack(side="left", padx=(11, 0))
        chevron = ui.icon_label(pill, "chevron-down", p.text_muted, 15, p.surface)
        chevron.pack(side="left", padx=(26, 15), pady=12)
        for widget in (pill, self.net_dot, self.net_icon, self.net_name, self.net_address, chevron):
            widget.configure(cursor="hand2")
            widget.bind("<Button-1>", self.open_network_menu)

        theme_button = ctk.CTkFrame(right, fg_color=p.surface, corner_radius=10, border_width=1,
                                    border_color=p.border, width=40, height=40)
        theme_button.pack(side="left", padx=(12, 0))
        theme_button.pack_propagate(False)
        other = "light" if pandora_theme.THEME_MODE == "dark" else "dark"
        sun = ui.icon_label(theme_button, "sun" if other == "light" else "moon", p.text, 19, p.surface)
        sun.place(relx=0.5, rely=0.5, anchor="center")
        for widget in (theme_button, sun):
            widget.configure(cursor="hand2")
            widget.bind("<Button-1>", lambda _e, m=other: self.set_theme(m))

    # home

    def build_home(self):
        p = self.palette
        self.home = ctk.CTkScrollableFrame(
            self.content, fg_color=p.bg, corner_radius=0,
            scrollbar_button_color=p.bg, scrollbar_button_hover_color=p.surface_alt,
        )
        self.home.place(relx=0, rely=0, relwidth=1, relheight=1)
        column = ctk.CTkFrame(self.home, fg_color="transparent")
        column.pack(fill="both", expand=True, padx=(26, 18), pady=(18, 20))

        self.build_hero(column)

        heading = ctk.CTkFrame(column, fg_color="transparent")
        heading.pack(fill="x", pady=(18, 12))
        ctk.CTkLabel(heading, text="Tools", font=font(18, "bold"), text_color=p.text, height=24).pack(side="left")
        ctk.CTkLabel(heading, text=f"Click a card, or press {MOD_LABEL.strip()} and its number", font=font(13),
                     text_color=p.text_muted, height=24).pack(side="left", padx=(8, 0), pady=(2, 0))

        self.cards_grid = ctk.CTkFrame(column, fg_color="transparent")
        self.cards_grid.pack(fill="x")
        for col in range(HOME_COLUMNS):
            self.cards_grid.grid_columnconfigure(col, weight=1, uniform="card")
        for tool in self.tools:
            self.home_cards[tool["file"]] = self.make_card(self.cards_grid, tool)
        self.layout_cards(self.tools)

        ctk.CTkLabel(column, text="Recent", font=font(16, "bold"), text_color=p.text, height=22,
                     anchor="w").pack(fill="x", pady=(16, 10))
        self.recent_card = ui.card(column, corner_radius=12)
        self.recent_card.pack(fill="x")
        self.refresh_recent()

    def build_hero(self, parent):
        p = self.palette
        hero = ui.card(parent, corner_radius=14)
        hero.pack(fill="x")
        hero.grid_columnconfigure(0, weight=1)

        left = ctk.CTkFrame(hero, fg_color="transparent")
        left.grid(row=0, column=0, sticky="nsew", padx=(24, 20), pady=(20, 18))
        ctk.CTkLabel(left, text=ui.spaced("Your network right now"), font=font(11, "bold"),
                     text_color=p.accent_text, height=15, anchor="w").pack(anchor="w")
        title_row = ctk.CTkFrame(left, fg_color="transparent")
        title_row.pack(anchor="w", pady=(2, 12))
        self.hero_title = ctk.CTkLabel(title_row, text="Checking…", font=font(28, "bold"), text_color=p.text, height=36)
        self.hero_title.pack(side="left")
        self.hero_subtitle = ctk.CTkLabel(title_row, text="", font=font(15), text_color=p.text_muted, height=22)
        self.hero_subtitle.pack(side="left", padx=(10, 0), pady=(8, 0))

        stats = ctk.CTkFrame(left, fg_color="transparent")
        stats.pack(fill="x")
        self.hero_stats = {}
        for col, (key, label) in enumerate((("ip", "IP address"), ("gateway", "Gateway"),
                                            ("signal", "Signal"), ("channel", "Channel"))):
            stats.grid_columnconfigure(col, weight=1, uniform="stat")
            cell = ctk.CTkFrame(stats, fg_color="transparent")
            cell.grid(row=0, column=col, sticky="w", padx=(0, 12))
            ctk.CTkLabel(cell, text=label, font=font(12), text_color=p.text_muted, height=16, anchor="w").pack(anchor="w")
            value_row = ctk.CTkFrame(cell, fg_color="transparent")
            value_row.pack(anchor="w", pady=(2, 0))
            value = ctk.CTkLabel(value_row, text="—",
                                 font=mono_font(15, "bold") if key in ("ip", "gateway") else font(15, "bold"),
                                 text_color=p.text, height=20)
            value.pack(side="left")
            self.hero_stats[key] = value
            if key == "signal":
                self.hero_signal_icon = ui.icon_label(value_row, "signal", p.surface, 17, p.surface)
                self.hero_signal_icon.pack(side="left", padx=(10, 0))

        ctk.CTkFrame(hero, fg_color=p.divider, width=1, height=1, corner_radius=0).grid(
            row=0, column=1, sticky="ns", pady=18)

        right = ctk.CTkFrame(hero, fg_color="transparent")
        right.grid(row=0, column=2, sticky="nsew", padx=(23, 24), pady=(18, 14))
        self.hero_last_scan = ctk.CTkLabel(right, text="", font=font(13), text_color=p.text_muted, height=17, anchor="w")
        self.hero_last_scan.pack(anchor="w", pady=(6, 0))
        count_row = ctk.CTkFrame(right, fg_color="transparent")
        count_row.pack(anchor="w", pady=(0, 6))
        self.hero_count = ctk.CTkLabel(count_row, text="", font=font(24, "bold"), text_color=p.text, height=32)
        self.hero_count.pack(side="left")
        self.hero_new = ui.badge(count_row, "", size=12)
        self.scan_button = ui.primary_button(right, "Scan this network", self.scan_current_network,
                                             icon_name="refresh", height=34, width=252, font=font(14, "bold"))
        self.scan_button.pack(anchor="w")
        self.refresh_hero()

    def make_card(self, parent, tool):
        p = self.palette
        card = ui.card(parent, corner_radius=12)
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.pack(fill="both", expand=True, padx=18, pady=(17, 13))

        top = ctk.CTkFrame(inner, fg_color="transparent")
        top.pack(fill="x")
        chip = ui.IconChip(top, tool["icon"], size=44, icon_size=23, radius=10)
        chip.pack(side="left")
        words = ctk.CTkFrame(top, fg_color="transparent")
        words.pack(side="left", padx=(14, 0))
        ctk.CTkLabel(words, text=tool["name"], font=font(16, "bold"), text_color=p.text, height=21, anchor="w").pack(anchor="w")
        ctk.CTkLabel(words, text=ui.spaced(tool["group"]), font=font(10, "bold"), text_color=p.text_faint,
                     height=14, anchor="w").pack(anchor="w", pady=(2, 0))
        popout = ui.icon_label(top, "external", p.surface, 16, p.surface)
        popout.pack(side="right", anchor="n", pady=(2, 0))

        blurb = ctk.CTkLabel(inner, text=tool["blurb"], font=font(13), text_color=p.text_muted, anchor="nw",
                             justify="left", wraplength=260, height=38)
        blurb.pack(fill="x", pady=(12, 9))
        ctk.CTkFrame(inner, fg_color=p.divider, height=1, corner_radius=0).pack(fill="x")
        footer = ctk.CTkFrame(inner, fg_color="transparent")
        footer.pack(fill="x", pady=(7, 0))
        dot = ctk.CTkLabel(footer, text="●", font=font(10), text_color=p.dot_idle, width=10, height=18)
        dot.pack(side="left")
        status = ctk.CTkLabel(footer, text="Idle", font=font(13), text_color=p.text_faint, height=18)
        status.pack(side="left", padx=(7, 0))
        if tool["shortcut"]:
            ctk.CTkLabel(footer, text=f"{MOD_LABEL}{tool['shortcut']}", font=font(12), text_color=p.text_faint,
                         height=18).pack(side="right")

        def on_resize(event):
            blurb.configure(wraplength=max(160, int(event.width / ui.scaling(card)) - 30))

        inner.bind("<Configure>", on_resize, add="+")

        state = {"hover": False}

        def set_hover(value):
            if state["hover"] == value:
                return
            state["hover"] = value
            card.configure(border_color=p.accent if value else p.border, border_width=2 if value else 1)
            ui.set_surface(card, p.surface_alt if value else p.surface)
            ui.set_icon(popout, "external", p.accent_text if value else p.surface, 16)

        def on_leave(event):
            # <Leave> also fires when moving onto a child widget - only
            # un-hover once the pointer has really left the card.
            x, y = card.winfo_pointerxy()
            inside = card.winfo_containing(x, y)
            while inside is not None and inside is not card:
                inside = inside.master
            if inside is None:
                set_hover(False)

        def bind_tree(widget):
            # customtkinter widgets bind their own inner canvas/label, so
            # only recurse into frames, and skip their raw inner canvases.
            widget.configure(cursor="hand2")
            widget.bind("<Enter>", lambda _e: set_hover(True), add="+")
            widget.bind("<Leave>", on_leave, add="+")
            if widget is popout:
                widget.bind("<Button-1>", lambda _e, m=tool["module"]: self.pop_out(m))
            else:
                widget.bind("<Button-1>", lambda _e, f=tool["file"]: self.show_tool(f))
            if isinstance(widget, ctk.CTkFrame):
                for child in widget.winfo_children():
                    if isinstance(child, (ctk.CTkBaseClass, tk.Label)):
                        bind_tree(child)

        bind_tree(card)
        return {"card": card, "dot": dot, "status": status, "tool": tool}

    def layout_cards(self, tools):
        # Only moves cards whose place actually changes: re-gridding a card
        # makes it (and everything in it) redraw, and this runs every time
        # the search box is cleared - i.e. on every page switch.
        wanted = {tool["file"]: divmod(index, HOME_COLUMNS) for index, tool in enumerate(tools)}
        for file, entry_ in self.home_cards.items():
            spot = wanted.get(file)
            if entry_.get("spot") == spot:
                continue
            entry_["spot"] = spot
            if spot is None:
                entry_["card"].grid_forget()
                continue
            row, col = spot
            pad_x = (0, 8) if col == 0 else (8, 0) if col == HOME_COLUMNS - 1 else 8
            entry_["card"].grid(row=row, column=col, sticky="nsew", padx=pad_x, pady=(0, 16))

    def refresh_recent(self):
        p = self.palette
        entries = ui.load_activity()[:RECENT_ROWS]
        now = time.time()
        signature = [(e.get("icon"), e.get("title"), e.get("detail"), e.get("running"),
                      ui.duration(now - e.get("started", now)) if e.get("running") else ui.ago(e.get("time", now), now))
                     for e in entries]
        if signature == getattr(self, "_recent_signature", None):
            return
        self._recent_signature = signature
        for child in self.recent_card.winfo_children():
            child.destroy()
        if not entries:
            ctk.CTkLabel(self.recent_card, text="Nothing yet - scans, monitors and keys you read show up here.",
                         font=font(13), text_color=p.text_faint, height=20).pack(anchor="w", padx=20, pady=14)
            return
        now = time.time()
        for index, entry_ in enumerate(entries):
            if index:
                ctk.CTkFrame(self.recent_card, fg_color=p.divider, height=1, corner_radius=0).pack(fill="x", padx=16)
            row = ctk.CTkFrame(self.recent_card, fg_color="transparent", height=36)
            row.pack(fill="x", padx=18, pady=(1 if index == 0 else 0, 1 if index == len(entries) - 1 else 0))
            row.grid_propagate(False)
            row.grid_columnconfigure(2, weight=1)
            row.grid_rowconfigure(0, weight=1)
            ui.icon_label(row, entry_.get("icon") or "monitor", p.secondary, 17, p.surface).grid(row=0, column=0, padx=(0, 13))
            ctk.CTkLabel(row, text=entry_.get("title", ""), font=font(13, "bold"), text_color=p.text,
                         height=18, anchor="w").grid(row=0, column=1, sticky="w")
            ctk.CTkLabel(row, text=entry_.get("detail", ""), font=font(13), text_color=p.text_muted,
                         height=18, anchor="w").grid(row=0, column=2, sticky="w", padx=(24, 16))
            if entry_.get("running"):
                when = f"running {ui.duration(now - entry_.get('started', now))}"
            else:
                when = ui.ago(entry_.get("time", now), now)
            ctk.CTkLabel(row, text=when, font=font(12), text_color=p.text_faint, height=18).grid(row=0, column=3, sticky="e")

    # --- network ---

    def network_poller(self):
        # Results go through a queue that poll_status() drains: Tk calls
        # must only be made from the main thread.
        while True:
            self.network_queue.put(read_network_state())
            time.sleep(NETWORK_POLL_SECONDS)

    def on_network_state(self, state):
        self.network_state = state
        self.network_loaded = True
        self.refresh_network_pill()
        self.refresh_hero()

    def current_adapter(self):
        adapters = self.network_state["adapters"]
        if not adapters:
            return None
        if self.network_choice:
            for adapter in adapters:
                if adapter["ip"] == self.network_choice:
                    return adapter
        with_gateway = [a for a in adapters if a.get("gateway")] or adapters
        return with_gateway[network_scanner.default_adapter_index(with_gateway)]

    def adapter_is_wifi(self, adapter) -> bool:
        wlan = self.network_state["wlan"]
        if not wlan or not adapter:
            return False
        if pandora_theme.IS_MAC:
            return adapter["name"] == "Wi-Fi"
        return bool(wlan.get("description")) and wlan.get("description") == adapter.get("description")

    def adapter_title(self, adapter) -> str:
        if self.adapter_is_wifi(adapter):
            return self.network_state["wlan"].get("ssid") or "Wi-Fi"
        return short_adapter_name(adapter["name"])

    @staticmethod
    def adapter_cidr(adapter) -> str:
        prefix = ipaddress.ip_network(f"{adapter['ip']}/{adapter['mask']}", strict=False).prefixlen
        return f"{adapter['ip']}/{prefix}"

    def refresh_network_pill(self):
        p = self.palette
        adapter = self.current_adapter()
        if adapter is None:
            ui.update(self.net_dot, text_color=p.dot_idle)
            ui.update(self.net_name, text="Not connected" if self.network_loaded else "Checking network…")
            ui.update(self.net_address, text="")
            return
        ui.update(self.net_dot, text_color=p.success)
        ui.set_icon(self.net_icon, "signal" if self.adapter_is_wifi(adapter) else "monitor", p.text, 17)
        ui.update(self.net_name, text=self.adapter_title(adapter))
        ip, prefix = self.adapter_cidr(adapter).split("/")
        ui.update(self.net_address, text=f"{ip} /{prefix}")

    def open_network_menu(self, event):
        p = self.palette
        menu = tk.Menu(self.root, tearoff=0, bg=p.surface_alt, fg=p.text, activebackground=p.accent,
                       activeforeground=p.on_accent, bd=0, font=(pandora_theme.FONT_FAMILY, 11))
        adapters = self.network_state["adapters"]
        if not adapters:
            menu.add_command(label="No networks to scan", state="disabled")
        current = self.current_adapter()
        for adapter in adapters:
            mark = "✓  " if current and adapter["ip"] == current["ip"] else "     "
            menu.add_command(
                label=f"{mark}{self.adapter_title(adapter)}   {self.adapter_cidr(adapter)}",
                command=lambda a=adapter: self.choose_network(a),
            )
        menu.tk_popup(event.x_root, event.y_root)

    def choose_network(self, adapter):
        self.network_choice = adapter["ip"]
        self.refresh_network_pill()
        self.refresh_hero()
        scanner = self.pages.get("network_scanner.py")
        if scanner and scanner.app is not None and hasattr(scanner.app, "prefill"):
            scanner.app.prefill(adapter_ip=adapter["ip"])

    def scan_target(self, adapter):
        """The subnet the scanner would scan for this adapter."""
        try:
            return str(network_scanner.subnet_for_adapter(adapter))
        except (AttributeError, ValueError):
            return None

    def refresh_hero(self):
        if not hasattr(self, "hero_title"):
            return
        p = self.palette
        adapter = self.current_adapter()
        wlan = self.network_state["wlan"]
        stats = self.hero_stats
        if adapter is None:
            ui.update(self.hero_title, text="Not connected" if self.network_loaded else "Checking…")
            ui.update(self.hero_subtitle, text="")
            for value in stats.values():
                ui.update(value, text="—")
            ui.set_icon(self.hero_signal_icon, "signal", p.surface, 17)
        else:
            is_wifi = self.adapter_is_wifi(adapter)
            ui.update(self.hero_title, text=self.adapter_title(adapter))
            description = (wlan.get("description") if is_wifi else None) or adapter.get("description") or ""
            ui.update(self.hero_subtitle, text=f"on {description}" if description else "")
            ui.update(stats["ip"], text=self.adapter_cidr(adapter))
            ui.update(stats["gateway"], text=adapter.get("gateway") or "—")
            if is_wifi and wlan.get("dbm") is not None:
                ui.update(stats["signal"], text=f"{wlan['dbm']} dBm {signal_quality(wlan['dbm'])}".replace("-", "−"))
                quality_color = p.success if wlan["dbm"] >= -67 else p.accent_text if wlan["dbm"] >= -75 else p.danger
                ui.set_icon(self.hero_signal_icon, "signal", quality_color, 17)
            else:
                ui.update(stats["signal"], text="Wired" if not is_wifi else "—")
                ui.set_icon(self.hero_signal_icon, "signal", p.surface, 17)
            if is_wifi and wlan.get("channel"):
                band = wlan.get("band") or ""
                ui.update(stats["channel"], text=f"{wlan['channel']} · {band}" if band else str(wlan["channel"]))
            else:
                ui.update(stats["channel"], text="—")

        record = network_scanner.last_scan(self.scan_target(adapter)) if adapter else None
        if record:
            ui.update(self.hero_last_scan, text=f"Last scan · {ui.ago(record['time'])}")
            ui.update(self.hero_count, text=f"{len(record['devices'])} devices")
            new = len(record.get("new", []))
            if new:
                ui.update(self.hero_new, text=f"{new} new")
                if not self.hero_new.winfo_manager():
                    self.hero_new.pack(side="left", padx=(10, 0), pady=(4, 0))
            else:
                self.hero_new.pack_forget()
        else:
            ui.update(self.hero_last_scan, text="Not scanned yet")
            ui.update(self.hero_count, text="— devices")
            self.hero_new.pack_forget()
        ui.update(self.scan_button, state="normal" if adapter else "disabled")

    def scan_current_network(self):
        adapter = self.current_adapter()
        if adapter:
            self.open_tool_with("network_scanner", {"adapter_ip": adapter["ip"], "scan": "1"})

    # --- search ---

    def search_placeholder(self):
        page = self.pages.get(self.current)
        if page and page.app is not None and hasattr(page.app, "search_var"):
            return "Search devices, IPs, MACs, or manufacturers"
        return "Search tools, or paste an IP / MAC to jump straight in"

    def reset_search(self):
        # Unfocus first: customtkinter only shows a placeholder in an entry
        # that isn't being typed in.
        self.root.focus_set()
        if self.search_entry.get():
            self.search_entry.delete(0, tk.END)
        ui.update(self.search_entry, placeholder_text=self.search_placeholder())
        self.layout_cards(self.tools)

    def clear_search(self):
        self.search_entry.delete(0, tk.END)
        self.on_search_typed()
        self.root.focus_set()

    def on_search_typed(self, _event=None):
        text = self.search_entry.get().strip()
        page = self.pages.get(self.current)
        if page and page.app is not None and hasattr(page.app, "search_var"):
            page.app.search_var.set(text)
            return
        if self.current != "home":
            return
        needle = text.lower()
        if not needle or IPV4_RE.match(text) or MAC_RE.match(text):
            self.layout_cards(self.tools)
        else:
            self.layout_cards([t for t in self.tools if needle in f"{t['name']} {t['title']} {t['blurb']} {t['group']}".lower()])

    def on_search_submit(self, _event=None):
        text = self.search_entry.get().strip()
        page = self.pages.get(self.current)
        if not text or (page and page.app is not None and hasattr(page.app, "search_var")):
            return
        if IPV4_RE.match(text):
            self.open_tool_with("ip_monitor", {"ip": text})
        elif MAC_RE.match(text):
            self.open_tool_with("mac_monitor", {"mac": text})
        else:
            needle = text.lower()
            match = next((t for t in self.tools if needle in f"{t['name']} {t['title']} {t['blurb']}".lower()), None)
            if match:
                self.show_tool(match["file"])

    # --- navigation ---

    def bind_shortcuts(self):
        for tool in self.tools:
            if tool["shortcut"]:
                self.root.bind(f"<{MOD}-Key-{tool['shortcut']}>", lambda _e, f=tool["file"]: self.show_tool(f))
        self.root.bind(f"<{MOD}-Key-0>", lambda _e: self.show_home())
        self.root.bind(f"<{MOD}-k>", lambda _e: self.search_entry.focus_set())
        self.root.bind(f"<{MOD}-K>", lambda _e: self.search_entry.focus_set())

    def select_nav(self, key):
        for nav_key, item in self.nav_items.items():
            item["set_selected"](nav_key == key)

    @staticmethod
    def raise_page(widget):
        # Pages stay placed on top of each other and are switched by raising
        # one above the rest. Hiding and re-showing (place_forget/place)
        # makes every customtkinter widget on the page redraw on the way back,
        # which shows as the page painting itself in piece by piece.
        getattr(widget, "_parent_frame", widget).tkraise()  # a scrollable frame's outer frame

    def hide_current(self):
        self.loading.place_forget()

    def show_home(self):
        if self.current == "home":
            return
        self.hide_current()
        self.current = "home"
        self.select_nav("home")
        self.raise_page(self.home)
        self.refresh_hero()
        self.refresh_recent()
        self.reset_search()

    def show_tool(self, file):
        page = self.pages[file]
        if self.current != file:
            self.hide_current()
            self.current = file
            self.select_nav(file)
            if page.frame is None:
                # Importing and building a tool can take a moment (e.g. the
                # scanner lists network adapters) - show that it's coming.
                self.loading_label.configure(text=f"Opening {page.tool['name']}…")
                self.loading.place(relx=0, rely=0, relwidth=1, relheight=1)
                self.loading.tkraise()
                self.root.after(30, lambda: self.build_page(page))
            else:
                self.raise_page(page.frame)
            self.reset_search()
        if page.app is not None and page.pending_options:
            self.apply_options(page)

    def open_tool_with(self, module, options):
        file = module + ".py"
        if file not in self.pages:
            return
        self.pages[file].pending_options.update(options)
        self.show_tool(file)

    def apply_options(self, page):
        options, page.pending_options = page.pending_options, {}
        if hasattr(page.app, "prefill"):
            try:
                page.app.prefill(**options)
            except Exception:
                traceback.print_exc()

    def build_page(self, page: ToolPage):
        p = self.palette
        page.frame = ctk.CTkFrame(self.content, fg_color=p.bg, corner_radius=0)
        try:
            module = importlib.import_module(page.tool["module"])
            app_class = next(
                obj for name, obj in vars(module).items()
                if isinstance(obj, type) and name.endswith("App") and obj.__module__ == module.__name__
            )
            host = ToolHost(page.frame, fg_color=p.bg)
            host.place(relx=0, rely=0, relwidth=1, relheight=1)
            page.app = app_class(host)
            if not page.pending_options and page.tool["module"] == "network_scanner":
                adapter = self.current_adapter()
                if adapter and hasattr(page.app, "prefill"):
                    page.app.prefill(adapter_ip=adapter["ip"])
        except Exception:
            for child in page.frame.winfo_children():
                child.destroy()
            page.app = None
            self.build_error(page, traceback.format_exc())

        self.loading.place_forget()
        page.frame.place(relx=0, rely=0, relwidth=1, relheight=1)
        if self.current == page.tool["file"]:
            self.reset_search()
        else:
            page.frame.lower()  # opened something else while this was building
        if page.app is not None and page.pending_options:
            self.apply_options(page)

    def build_error(self, page: ToolPage, details: str):
        p = self.palette
        box_card = ui.card(page.frame)
        box_card.place(relx=0.5, y=24, anchor="n", relwidth=0.9)
        ctk.CTkLabel(box_card, text=f"{page.tool['name']} couldn't open", font=font(18, "bold"),
                     text_color=p.danger).pack(anchor="w", padx=24, pady=(22, 8))
        box = ctk.CTkTextbox(box_card, height=260, font=mono_font(12))
        box.pack(fill="x", padx=24, pady=(0, 22))
        box.insert("1.0", details)
        box.configure(state="disabled")

    def pop_out(self, module):
        try:
            ui.launch_standalone(module)
        except OSError as exc:
            messagebox.showerror("Couldn't open window", str(exc))

    # --- status ---

    def tool_status(self, page: ToolPage):
        """(tone, text) for a tool's home card."""
        if page.app is not None and hasattr(page.app, "status_summary"):
            try:
                return page.app.status_summary()
            except Exception:
                return ("idle", "Idle")
        module = page.tool["module"]
        if module == "network_scanner":
            adapter = self.current_adapter()
            record = network_scanner.last_scan(self.scan_target(adapter)) if adapter else None
            if record:
                return ("done", f"Last: {len(record['devices'])} devices")
        if module == "wifi_monitor" and self.network_state["wlan"].get("dbm") is not None:
            return ("idle", f"{self.network_state['wlan']['dbm']} dBm now".replace("-", "−"))
        return ("idle", "Idle")

    def poll_status(self):
        p = self.palette
        try:
            while True:
                self.on_network_state(self.network_queue.get_nowait())
        except queue.Empty:
            pass
        for file, page in self.pages.items():
            tone, text = self.tool_status(page)
            card = self.home_cards[file]
            ui.update(card["dot"], text_color=ui.tone_color(tone))
            ui.update(card["status"], text=text, text_color=p.text_soft if tone != "idle" or text != "Idle" else p.text_faint)
            ui.update(self.nav_items[file]["dot"], text="●" if tone == "active" else "")
        if self.update_note:
            self.show_update_state(self.update_note[1])
            self.update_note = None
        self.root.after(STATUS_POLL_MS, self.poll_status)

    def check_for_update(self):
        """Compares this version against the latest GitHub release, so the
        sidebar can say whether there's a newer one."""
        try:
            request = urllib.request.Request(RELEASES_API, headers={"User-Agent": "ProgrammersPandora"})
            with urllib.request.urlopen(request, timeout=5) as response:
                latest = json.load(response).get("tag_name", "").lstrip("vV")
        except (OSError, ValueError):
            return

        def as_tuple(version):
            return tuple(int(part) for part in re.findall(r"\d+", version)[:3])

        if not latest:
            return
        newer = as_tuple(latest) > as_tuple(pandora_theme.APP_VERSION)
        self.update_note = ("newer", latest) if newer else ("current", None)

    def show_update_state(self, newer_version):
        p = self.palette
        if newer_version:
            self.version_dot.configure(text_color=p.accent_text)
            self.version_label.configure(text=f"v{pandora_theme.APP_VERSION} · v{newer_version} available", cursor="hand2")
            self.version_label.bind("<Button-1>", lambda _e: webbrowser.open(RELEASES_PAGE))
        else:
            self.version_dot.configure(text_color=p.success)
            self.version_label.configure(text=f"v{pandora_theme.APP_VERSION} · up to date")

    # --- theme ---

    def set_theme(self, mode):
        if mode == pandora_theme.THEME_MODE:
            return
        busy = [page.tool["name"] for page in self.pages.values() if page.is_busy()]
        if busy and not messagebox.askyesno(
            "Switch theme",
            "Switching theme restarts Pandora, which stops: " + ", ".join(busy) + ".\n\nSwitch anyway?",
        ):
            return
        pandora_theme.set_theme_mode(mode)
        # Every widget bakes its colors in when it's built, so the simplest
        # reliable re-theme is a fresh start of the app.
        command = [sys.executable] if FROZEN else [sys.executable, os.path.abspath(__file__)]
        try:
            subprocess.Popen(command, cwd=ROOT_DIR, **SUBPROCESS_FLAGS)
        except OSError as exc:
            messagebox.showerror("Restart failed", f"Theme saved - it applies next launch.\n\n{exc}")
            return
        self.root.destroy()


if __name__ == "__main__":
    root = ctk.CTk()
    set_window_icon(root)
    app = PandoraHome(root)
    style_title_bar(root)
    root.mainloop()
