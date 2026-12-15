"""
Shared UI kit for Programmer's Pandora
---------------------------------------
Building blocks every page uses, so the launcher and the tools share one
look: tinted line icons, icon chips, badges, buttons, cards and page headers.

Also holds the two things that let tools work together inside the launcher:

- Recent activity: tools call record_activity() when they do something
  worth remembering (a scan, a monitor started, a key read). It's saved to
  recent_activity.json and shown on the launcher's home page.
- Cross-tool actions: open_tool("ip_monitor", ip="192.168.1.57") opens
  another tool with a value filled in - as a page of the launcher when the
  tool is running inside it, or as its own window when run standalone. Tools
  receive those values in their app's prefill(**options) method.

Icons come from Logo/ui/icons.json, alpha masks pre-rendered at every size
by installer/make_tool_icons.py, tinted here to any color - Tk can't draw
smooth vector icons itself, and this keeps the app free of an image library.
"""

import base64
import json
import os
import queue
import struct
import subprocess
import sys
import threading
import time
import warnings
import zlib

import tkinter as tk
from tkinter import messagebox

import pandora_theme
from pandora_theme import ctk, font, IS_WINDOWS, SUBPROCESS_FLAGS

# customtkinter warns whenever it's given a plain Tk image instead of its
# own CTkImage (which needs Pillow); ours are already rendered at the
# display's scale, so the warning doesn't apply.
warnings.filterwarnings("ignore", message=r".*Given image is not CTkImage.*")

ICONS_FILE = os.path.join(pandora_theme.RESOURCE_DIR, "Logo", "ui", "icons.json")
ACTIVITY_FILE = os.path.join(pandora_theme.STATE_DIR, "recent_activity.json")
MAX_ACTIVITY = 30

_icon_data = None
_icon_cache = {}


def p():
    """The active palette (read at call time, after any theme switch)."""
    return pandora_theme.palette


def scaling(widget) -> float:
    try:
        return ctk.ScalingTracker.get_widget_scaling(widget)
    except (KeyError, AttributeError):
        return 1.0


def spaced(text: str) -> str:
    """Uppercase label with a little letter-spacing, which Tk has no setting
    for - thin spaces between the letters stand in for it."""
    return " ".join(text.upper()).replace("   ", "   ")


def _png(px: int, color: str, mask: bytes) -> bytes:
    r, g, b = (int(color.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
    row_rgb = bytes((r, g, b)) * px
    raw = bytearray()
    for y in range(px):
        row = bytearray(px * 4)
        row[0::4], row[1::4], row[2::4] = row_rgb[0::3], row_rgb[1::3], row_rgb[2::3]
        row[3::4] = mask[y * px:(y + 1) * px]
        raw += b"\x00" + row

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", px, px, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b"")


def icon(name: str, color: str, size: int, widget=None):
    """A line icon as a Tk image, `size` logical pixels square, in `color`.
    Returns None if the icon file is missing, so callers can skip it."""
    global _icon_data
    if _icon_data is None:
        try:
            with open(ICONS_FILE, "r", encoding="utf-8") as f:
                _icon_data = json.load(f)
        except (OSError, ValueError):
            _icon_data = {"sizes": [0, 0], "icons": {}}
    sizes = _icon_data["icons"].get(name)
    if not sizes:
        return None
    low, high = _icon_data["sizes"]
    px = max(low, min(high, round(size * scaling(widget))))
    key = (name, color, px)
    if key not in _icon_cache:
        mask = zlib.decompress(base64.b64decode(sizes[str(px)]))
        data = base64.b64encode(_png(px, color, mask))
        _icon_cache[key] = tk.PhotoImage(master=widget, data=data)
    return _icon_cache[key]


def icon_label(parent, name, color, size, bg):
    """A bare icon. `bg` must match whatever it sits on - plain Tk labels
    can't be transparent."""
    image = icon(name, color, size, parent)
    label = tk.Label(parent, image=image, bg=bg, bd=0, highlightthickness=0, padx=0, pady=0)
    label.image = image
    return label


def set_icon(label, name, color, size):
    if getattr(label, "_icon_key", None) == (name, color, size):
        return
    image = icon(name, color, size, label)
    label.configure(image=image)
    label.image = image
    label._icon_key = (name, color, size)


def update(widget, **options):
    """configure() that only touches options whose value actually changed.
    Every configure() makes a customtkinter widget redraw itself, so code
    that refreshes on a timer goes through this to keep the UI still."""
    state = widget.__dict__.setdefault("_ui_state", {})
    changed = {key: value for key, value in options.items() if state.get(key, update) != value}
    if changed:
        widget.configure(**changed)
        state.update(changed)


class IconChip(ctk.CTkFrame):
    """An icon on a small rounded tile - amber on a warm tint by default,
    like the tool icons throughout the app."""

    def __init__(self, parent, name, size=44, icon_size=None, tone="accent", radius=10):
        palette = p()
        fill, color = {
            "accent": (palette.accent_soft, palette.accent_text),
            "secondary": (palette.secondary_soft, palette.secondary),
        }[tone]
        super().__init__(parent, width=size, height=size, corner_radius=radius, fg_color=fill)
        self.pack_propagate(False)
        self.grid_propagate(False)
        self.icon = icon_label(self, name, color, icon_size or round(size * 0.5), fill)
        self.icon.place(relx=0.5, rely=0.5, anchor="center")

    def bind_all_parts(self, sequence, func):
        for widget in (self, self.icon):
            widget.bind(sequence, func, add="+")


def set_surface(frame, color: str) -> None:
    """Changes a frame's fill and repaints everything sitting directly on
    it (customtkinter only does that one level deep, and plain Tk labels -
    like icons - not at all)."""
    frame.configure(fg_color=color)
    _repaint_children(frame, color)


def _repaint_children(parent, color):
    for child in parent.winfo_children():
        if isinstance(child, ctk.CTkBaseClass):
            child.configure(bg_color=color)
            try:
                transparent = child.cget("fg_color") == "transparent"
            except (ValueError, tk.TclError, AttributeError):
                transparent = False
            if transparent and isinstance(child, ctk.CTkFrame):
                _repaint_children(child, color)
        elif isinstance(child, tk.Label):
            child.configure(bg=color)


def badge(parent, text, tone="accent", size=11):
    palette = p()
    fill, color = {
        "accent": (palette.accent_soft, palette.accent_text),
        "secondary": (palette.secondary_soft, palette.secondary),
        "neutral": (palette.surface_alt, palette.text_muted),
    }[tone]
    # Padded with en spaces rather than padx, which customtkinter doesn't
    # account for when sizing the label (so the text gets clipped).
    return ctk.CTkLabel(
        parent, text=f"\u2002{text}\u2002", font=font(size, "bold"), fg_color=fill, text_color=color,
        corner_radius=6, height=20,
    )


def tone_color(tone: str) -> str:
    palette = p()
    return {
        "active": palette.success,
        "done": palette.accent_text,
        "error": palette.danger,
    }.get(tone, palette.dot_idle)


def card(parent, **kwargs):
    palette = p()
    options = {"fg_color": palette.surface, "corner_radius": 14, "border_width": 1, "border_color": palette.border}
    options.update(kwargs)
    return ctk.CTkFrame(parent, **options)


def _button(parent, text, icon_name, command, fill, hover, text_color, icon_color, height, border=None, **kwargs):
    image = icon(icon_name, icon_color, 17, parent) if icon_name else None
    options = dict(
        text=text, image=image, compound="left", command=command, height=height, corner_radius=8,
        fg_color=fill, hover_color=hover, text_color=text_color, font=font(14, "bold"),
        text_color_disabled=p().text_faint,
    )
    if border:
        options.update(border_width=1, border_color=border)
    options.update(kwargs)
    return ctk.CTkButton(parent, **options)


def primary_button(parent, text, command=None, icon_name=None, height=36, **kwargs):
    palette = p()
    return _button(parent, text, icon_name, command, palette.accent, palette.accent_hover,
                   palette.on_accent, palette.on_accent, height, **kwargs)


def secondary_button(parent, text, command=None, icon_name=None, height=36, **kwargs):
    palette = p()
    return _button(parent, text, icon_name, command, palette.surface_alt, palette.border,
                   palette.text, palette.text, height, **kwargs)


def outline_button(parent, text, command=None, icon_name=None, height=36, **kwargs):
    palette = p()
    return _button(parent, text, icon_name, command, palette.surface, palette.surface_alt,
                   palette.text, palette.text, height, border=palette.border, **kwargs)


def field_label(parent, text):
    return ctk.CTkLabel(parent, text=text, font=font(11), text_color=p().text_faint, height=15, anchor="w")


def entry(parent, mono=False, **kwargs):
    palette = p()
    options = dict(
        font=pandora_theme.mono_font(14) if mono else font(14), height=38, corner_radius=8, border_width=0,
        fg_color=palette.surface_alt, text_color=palette.text, placeholder_text_color=palette.text_faint,
    )
    options.update(kwargs)
    return ctk.CTkEntry(parent, **options)


def page_header(parent, icon_name, title, subtitle):
    """The heading every tool page starts with: icon chip, title and a
    one-line description. Returns (header, actions) - put buttons that
    belong to the whole page (e.g. Export) in `actions`."""
    palette = p()
    header = ctk.CTkFrame(parent, fg_color="transparent")
    IconChip(header, icon_name, size=44, icon_size=24, radius=10).pack(side="left", anchor="n", pady=(1, 0))
    words = ctk.CTkFrame(header, fg_color="transparent")
    words.pack(side="left", anchor="n", padx=(14, 0), fill="x", expand=True)
    ctk.CTkLabel(words, text=title, font=font(23, "bold"), text_color=palette.text, height=28, anchor="w").pack(anchor="w")
    ctk.CTkLabel(words, text=subtitle, font=font(14), text_color=palette.text_muted, height=18, anchor="w").pack(anchor="w")
    # height=1: an empty CTkFrame otherwise asks for 200px and stretches the header.
    actions = ctk.CTkFrame(header, fg_color="transparent", width=1, height=1)
    actions.pack(side="right", anchor="n")
    return header, actions


def copy_to_clipboard(widget, value: str):
    widget.clipboard_clear()
    widget.clipboard_append(value)
    widget.update()


def ago(timestamp: float, now: float = None) -> str:
    seconds = max(0, (now or time.time()) - timestamp)
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        hours = int(seconds // 3600)
        return f"{hours} hr ago" if hours == 1 else f"{hours} hrs ago"
    if seconds < 2 * 86400:
        return "yesterday"
    return f"{int(seconds // 86400)} days ago"


def duration(seconds: float) -> str:
    if seconds < 60:
        return f"{int(seconds)} s"
    if seconds < 3600:
        return f"{int(seconds // 60)} min"
    return f"{seconds / 3600:.1f} hr"


# --- recent activity ---

_activity_listeners = []


def load_activity() -> list:
    try:
        with open(ACTIVITY_FILE, "r", encoding="utf-8") as f:
            entries = json.load(f)
        return entries if isinstance(entries, list) else []
    except (OSError, ValueError):
        return []


def _save_activity(entries: list) -> None:
    try:
        with open(ACTIVITY_FILE, "w", encoding="utf-8") as f:
            json.dump(entries[:MAX_ACTIVITY], f, indent=1)
    except OSError:
        pass


def record_activity(key: str, icon_name: str, title: str, detail: str = "", running: bool = False) -> None:
    """Adds (or, for an existing key, updates and moves to the top) an entry
    in Recent. `running` entries show how long they've been going."""
    entries = load_activity()
    previous = next((e for e in entries if e.get("key") == key), None)
    entries = [e for e in entries if e.get("key") != key]
    now = time.time()
    entries.insert(0, {
        "key": key, "icon": icon_name, "title": title, "detail": detail, "running": running,
        "started": previous["started"] if previous and previous.get("running") and running else now,
        "time": now,
    })
    _save_activity(entries)
    for listener in list(_activity_listeners):
        listener()


def finish_activity(key: str, detail: str = None, title: str = None) -> None:
    entries = load_activity()
    for entry_ in entries:
        if entry_.get("key") == key and entry_.get("running"):
            entry_["running"] = False
            entry_["time"] = time.time()
            if detail is not None:
                entry_["detail"] = detail
            if title is not None:
                entry_["title"] = title
            _save_activity(entries)
            for listener in list(_activity_listeners):
                listener()
            return


def add_activity_listener(callback) -> None:
    _activity_listeners.append(callback)


def settle_stale_activity() -> None:
    """Marks anything still "running" from a previous session as stopped -
    called once at launch, when nothing can be running yet."""
    entries = load_activity()
    changed = False
    for entry_ in entries:
        if entry_.get("running"):
            entry_["running"] = False
            entry_["detail"] = "stopped when Pandora closed"
            changed = True
    if changed:
        _save_activity(entries)


# --- cross-tool actions ---

_tool_opener = None


def set_tool_opener(callback) -> None:
    """Registered by the launcher: callback(module_name, options)."""
    global _tool_opener
    _tool_opener = callback


def open_tool(module: str, **options) -> None:
    if _tool_opener is not None:
        _tool_opener(module, options)
    else:
        launch_standalone(module, **options)


def launch_standalone(module: str, **options) -> None:
    """Starts a tool as its own window, passing options as --key=value."""
    args = [f"--{key}={value}" for key, value in options.items()]
    if getattr(sys, "frozen", False):
        command = [os.path.join(pandora_theme.APP_DIR, module + (".exe" if IS_WINDOWS else ""))] + args
    else:
        command = [sys.executable, os.path.join(pandora_theme.RESOURCE_DIR, module + ".py")] + args
    subprocess.Popen(command, cwd=pandora_theme.APP_DIR, **SUBPROCESS_FLAGS)


def argv_options() -> dict:
    """The --key=value options a standalone tool was started with."""
    options = {}
    for arg in sys.argv[1:]:
        if arg.startswith("--") and "=" in arg:
            key, value = arg[2:].split("=", 1)
            options[key] = value
    return options


def run_standalone(app_class) -> None:
    """The standard `if __name__ == "__main__"` body for a tool script."""
    root = ctk.CTk()
    pandora_theme.set_window_icon(root)
    root.configure(fg_color=p().bg)
    app = app_class(root)
    options = argv_options()
    if options and hasattr(app, "prefill"):
        app.prefill(**options)
    pandora_theme.style_title_bar(root)
    root.mainloop()


# --- shared page layout for the "watch until it shows up" monitors ---

class WatchPage:
    """Page layout and lifecycle shared by IP Monitor and MAC Monitor: a
    target to watch, Start/Stop, live stats, a log of checks, and the match
    once it turns up. Subclasses supply the details (see the class
    attributes below) plus validate() and scan_loop()."""

    icon_name = "target"
    title = ""
    subtitle = ""
    field = ""             # e.g. "IP address"
    placeholder = ""
    hint = ""              # how it works, one line
    activity_key = ""      # prefix for its Recent entries
    found_label = ""       # the value that turns up, e.g. "MAC address"

    def __init__(self, root):
        self.root = root
        palette = p()
        root.configure(fg_color=palette.bg)
        self.stop_event = None
        self.worker_thread = None
        self.gui_queue = queue.Queue()
        self.target = None
        self.started = None
        self.checks = 0
        self.found = None  # (target, value, time)

        page = ctk.CTkFrame(root, fg_color="transparent")
        page.pack(fill="both", expand=True, padx=32, pady=(24, 16))
        header, _actions = page_header(page, self.icon_name, self.title, self.subtitle)
        header.pack(fill="x")

        controls = card(page)
        controls.pack(fill="x", pady=(20, 0))
        field_label(controls, self.field).grid(row=0, column=0, sticky="w", padx=(18, 0), pady=(11, 2))
        self.entry = entry(controls, mono=True, width=240, height=30, corner_radius=6, placeholder_text=self.placeholder)
        self.entry.grid(row=1, column=0, sticky="w", padx=(18, 0), pady=(0, 13))
        self.entry.bind("<Return>", lambda e: self.start())
        self.start_button = primary_button(controls, "Start watching", self.start, icon_name="eye", width=160)
        self.start_button.grid(row=0, column=1, rowspan=2, padx=(16, 0), pady=(11, 13), sticky="s")
        self.stop_button = secondary_button(controls, "Stop", self.stop, icon_name="stop", width=96, state="disabled")
        self.stop_button.grid(row=0, column=2, rowspan=2, padx=(10, 0), pady=(11, 13), sticky="s")
        controls.grid_columnconfigure(3, weight=1)
        ctk.CTkLabel(controls, text=self.hint, font=font(13), text_color=palette.text_muted, height=18,
                     justify="right", anchor="e").grid(row=0, column=3, rowspan=2, sticky="e", padx=(16, 22))

        body = ctk.CTkFrame(page, fg_color="transparent")
        body.pack(fill="both", expand=True, pady=(15, 0))
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(1, weight=1)

        stats = ctk.CTkFrame(body, fg_color="transparent")
        stats.grid(row=0, column=0, sticky="ew")
        self.stat_values = {}
        for col, (key, label) in enumerate((("state", "Status"), ("elapsed", "Watching for"), ("checks", "Checks"))):
            stats.grid_columnconfigure(col, weight=1, uniform="stat")
            tile = card(stats, height=72, corner_radius=12)
            tile.grid(row=0, column=col, sticky="ew", padx=(0 if col == 0 else 8, 0 if col == 2 else 8))
            tile.pack_propagate(False)
            ctk.CTkLabel(tile, text=label, font=font(12), text_color=palette.text_muted, height=16,
                         anchor="w").pack(anchor="w", padx=18, pady=(12, 0))
            row = ctk.CTkFrame(tile, fg_color="transparent")
            row.pack(anchor="w", padx=18, pady=(2, 0))
            if key == "state":
                self.state_dot = ctk.CTkLabel(row, text="●", font=font(11), text_color=palette.dot_idle, width=10, height=26)
                self.state_dot.pack(side="left", padx=(0, 8))
            value = ctk.CTkLabel(row, text="Idle" if key == "state" else "—", font=font(19, "bold"),
                                 text_color=palette.text, height=26)
            value.pack(side="left")
            self.stat_values[key] = value

        log_card = card(body, corner_radius=12)
        log_card.grid(row=1, column=0, sticky="nsew", pady=(15, 0))
        ctk.CTkLabel(log_card, text=spaced("Activity"), font=font(11, "bold"), text_color=palette.text_faint,
                     height=15, anchor="w").pack(anchor="w", padx=20, pady=(14, 6))
        self.log = ctk.CTkTextbox(log_card, font=pandora_theme.mono_font(13), fg_color=palette.surface,
                                  text_color=palette.text_muted, border_width=0, wrap="none", activate_scrollbars=True)
        self.log.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        self.log.configure(state="disabled")

        self.result = card(body, width=300, corner_radius=12)
        self.result.grid(row=0, column=1, rowspan=2, sticky="nsew", padx=(16, 0))
        self.result.pack_propagate(False)
        self.show_result()

        self.root.after(200, self.poll_queue)
        self.root.after(1000, self.tick)

    # subclass hooks
    def validate(self, value):
        """Returns the normalized target, or None (after telling the user
        what's wrong) if it isn't valid."""
        raise NotImplementedError

    def scan_loop(self, target, stop_event, gui_queue):
        raise NotImplementedError

    def found_rows(self, target, value):
        """[(label, value)] shown once the target turns up."""
        raise NotImplementedError

    def next_steps(self, target, value):
        """[(text, icon, command)] buttons under a match."""
        return []

    # lifecycle
    def start(self):
        if self.worker_thread is not None and self.worker_thread.is_alive():
            return
        target = self.validate(self.entry.get().strip())
        if target is None:
            return
        self.target = target
        self.started = time.time()
        self.checks = 0
        self.found = None
        self.stop_event = threading.Event()
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.entry.configure(state="disabled")
        self.set_state("active", "Watching")
        self.write_log(f"Started watching {target}")
        record_activity(f"{self.activity_key}:{target}", self.icon_name, f"Watching {target}",
                        "waiting for it to come online", running=True)
        self.show_result()
        self.worker_thread = threading.Thread(target=self.scan_loop, args=(target, self.stop_event, self.gui_queue),
                                              daemon=True)
        self.worker_thread.start()

    def stop(self, reason="Stopped"):
        if self.stop_event is not None:
            self.stop_event.set()
        self.start_button.configure(state="normal")
        self.stop_button.configure(state="disabled")
        self.entry.configure(state="normal")
        if self.target and not self.found:
            self.set_state("idle", reason)
            self.write_log(reason)
            finish_activity(f"{self.activity_key}:{self.target}", detail=f"{reason.lower()} after {duration(time.time() - self.started)}",
                            title=f"Watched {self.target}")

    def set_state(self, tone, text):
        update(self.state_dot, text_color=tone_color(tone))
        update(self.stat_values["state"], text=text)

    def write_log(self, line):
        stamp = time.strftime("%H:%M:%S")
        self.log.configure(state="normal")
        self.log.insert("end", f"{stamp}  {line}\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def tick(self):
        if self.started and (self.worker_thread is not None and self.worker_thread.is_alive()):
            update(self.stat_values["elapsed"], text=duration(time.time() - self.started))
        self.root.after(1000, self.tick)

    def show_result(self):
        palette = p()
        for child in self.result.winfo_children():
            child.destroy()
        inner = ctk.CTkFrame(self.result, fg_color="transparent")
        if not self.found:
            inner.place(relx=0.5, rely=0.42, anchor="center")
            IconChip(inner, self.icon_name, size=52, icon_size=28, tone="secondary", radius=12).pack()
            watching = self.worker_thread is not None and self.worker_thread.is_alive()
            ctk.CTkLabel(inner, text="Waiting for it…" if watching else "Nothing to show yet", font=font(16, "bold"),
                         text_color=palette.text, height=22).pack(pady=(12, 2))
            ctk.CTkLabel(inner, text=f"Its {self.found_label} shows up here\nonce it comes online.", font=font(13),
                         text_color=palette.text_muted, height=36, justify="center").pack()
            return
        target, value, when = self.found
        inner.pack(fill="both", expand=True, padx=20, pady=(20, 18))
        top = ctk.CTkFrame(inner, fg_color="transparent")
        top.pack(fill="x")
        IconChip(top, "check", size=52, icon_size=28, tone="secondary", radius=12).pack(side="left")
        names = ctk.CTkFrame(top, fg_color="transparent")
        names.pack(side="left", padx=(14, 0))
        ctk.CTkLabel(names, text="Online", font=font(19, "bold"), text_color=palette.text, height=25, anchor="w").pack(anchor="w")
        ctk.CTkLabel(names, text=f"found {time.strftime('%I:%M %p', time.localtime(when)).lstrip('0')}", font=font(14),
                     text_color=palette.text_muted, height=19, anchor="w").pack(anchor="w")
        facts = ctk.CTkFrame(inner, fg_color="transparent")
        facts.pack(fill="x", pady=(14, 0))
        for index, (label, fact) in enumerate(self.found_rows(target, value)):
            if index:
                ctk.CTkFrame(facts, fg_color=palette.divider, height=1, corner_radius=0).pack(fill="x")
            row = ctk.CTkFrame(facts, fg_color="transparent", height=36)
            row.pack(fill="x")
            row.pack_propagate(False)
            ctk.CTkLabel(row, text=label, font=font(13), text_color=palette.text_muted, height=18).pack(side="left")
            copy = icon_label(row, "copy", palette.text_muted, 14, palette.surface)
            copy.pack(side="right", padx=(8, 0))
            copy.configure(cursor="hand2")
            copy.bind("<Button-1>", lambda e, v=fact, l=label: self.copy(v, l))
            ctk.CTkLabel(row, text=fact, font=pandora_theme.mono_font(13), text_color=palette.text, height=18).pack(side="right")
        steps = self.next_steps(target, value)
        if steps:
            ctk.CTkLabel(inner, text=spaced("Next steps"), font=font(11, "bold"), text_color=palette.text_faint,
                         height=15, anchor="w").pack(anchor="w", pady=(16, 8))
            for index, (text, icon_name, command) in enumerate(steps):
                make = primary_button if index == 0 else secondary_button
                make(inner, text, command, icon_name=icon_name, height=37).pack(fill="x", pady=(0, 9))

    def copy(self, value, label):
        copy_to_clipboard(self.root, value)
        self.write_log(f"Copied {label.lower()}: {value}")

    def poll_queue(self):
        try:
            while True:
                kind, payload = self.gui_queue.get_nowait()
                if kind == "check":
                    self.checks += 1
                    update(self.stat_values["checks"], text=str(self.checks))
                    self.write_log(payload)
                elif kind == "status":
                    self.write_log(payload)
                elif kind == "found":
                    target, value = payload
                    self.found = (target, value, time.time())
                    self.stop_event.set()
                    self.start_button.configure(state="normal")
                    self.stop_button.configure(state="disabled")
                    self.entry.configure(state="normal")
                    self.set_state("done", "Found")
                    self.write_log(f"Found {target} - {self.found_label} {value}")
                    rows = dict(self.found_rows(target, value))
                    finish_activity(f"{self.activity_key}:{target}", title=f"Found {target}",
                                    detail=f"{self.found_label} {rows.get(self.found_label, value)}")
                    self.show_result()
                    if not self.root.winfo_viewable():
                        # Running in the background (another page is open, or
                        # the window is minimized) - make sure it's noticed.
                        messagebox.showinfo("Device online", f"{target} is online.\n\n{self.found_label}: {value}")
                elif kind == "error":
                    self.stop(reason="Stopped - error")
                    self.write_log(f"Error: {payload}")
        except queue.Empty:
            pass
        self.root.after(200, self.poll_queue)

    # launcher hooks
    def status_summary(self):
        if self.worker_thread is not None and self.worker_thread.is_alive():
            return ("active", f"Watching {self.target}")
        if self.found:
            return ("done", f"Found {self.found[0]}")
        return ("idle", "Idle")
