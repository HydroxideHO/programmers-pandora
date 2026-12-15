"""
WiFi Signal Monitor
-------------------
Simple GUI tool that live-polls the currently connected WiFi interface and
displays the access point's BSSID (MAC address), SSID, and signal strength.

How it works:
- Windows: repeatedly runs `netsh wlan show interfaces` and parses the
  SSID, BSSID, signal percentage, radio type, and channel from its output.
- macOS: repeatedly runs `system_profiler SPAirPortDataType` (there's no
  netsh equivalent) and parses the same fields from its "Current Network
  Information" section - except BSSID, which recent macOS simply doesn't
  expose through this command (Apple's own privacy restriction, not a gap
  in this tool); that field just stays blank there.
- Shows signal in dBm (Windows reports it directly as Rssi on current
  versions, otherwise it's estimated from the signal percentage) with a
  chart of the last few minutes, so you can see it change as you move.

Uses the vendored customtkinter package in vendor/ for its UI, plus the
rest of the Python standard library.
"""

import re
import subprocess
import threading
import time
import queue
import tkinter as tk

import pandora_ui as ui
from pandora_theme import ctk, palette, font, mono_font, FONT_FAMILY, IS_MAC, SUBPROCESS_FLAGS

HISTORY_POINTS = 180  # samples kept for the chart (3 minutes at 1/s on Windows)

POLL_SECONDS = 3.0 if IS_MAC else 1.0  # system_profiler is much slower to shell out to than netsh

FIELD_PATTERNS = {
    "ssid": re.compile(r"^\s*SSID\s*:\s*(.+?)\s*$", re.MULTILINE),
    "bssid": re.compile(r"^\s*AP BSSID\s*:\s*(.+?)\s*$", re.MULTILINE),
    "signal": re.compile(r"^\s*Signal\s*:\s*(\d+)%", re.MULTILINE),
    "rssi": re.compile(r"^\s*Rssi\s*:\s*(-?\d+)", re.MULTILINE),
    "radio": re.compile(r"^\s*Radio type\s*:\s*(.+?)\s*$", re.MULTILINE),
    "channel": re.compile(r"^\s*Channel\s*:\s*(\d+)", re.MULTILINE),
    "state": re.compile(r"^\s*State\s*:\s*(.+?)\s*$", re.MULTILINE),
    "description": re.compile(r"^\s*Description\s*:\s*(.+?)\s*$", re.MULTILINE),
    "band": re.compile(r"^\s*Band\s*:\s*(.+?)\s*$", re.MULTILINE),
}


def band_for_channel(channel) -> str:
    """Best guess at the band from the channel alone (6 GHz reuses 5 GHz's
    channel numbers, so it can't be told apart this way)."""
    try:
        return "2.4 GHz" if int(channel) <= 14 else "5 GHz"
    except (TypeError, ValueError):
        return ""


def signal_percent_to_dbm(percent: int) -> int:
    return (percent // 2) - 100


def dbm_to_signal_percent(dbm: int) -> int:
    return max(0, min(100, (dbm + 100) * 2))


def get_wlan_status_windows() -> dict:
    output = subprocess.run(
        ["netsh", "wlan", "show", "interfaces"], capture_output=True, text=True, **SUBPROCESS_FLAGS
    ).stdout

    info = {}
    for key, pattern in FIELD_PATTERNS.items():
        match = pattern.search(output)
        info[key] = match.group(1) if match else None

    if info["signal"] is not None:
        info["signal"] = int(info["signal"])

    if not info["band"]:
        info["band"] = band_for_channel(info["channel"])

    if info["rssi"] is not None:
        info["dbm"] = int(info["rssi"])
    elif info["signal"] is not None:
        info["dbm"] = signal_percent_to_dbm(info["signal"])
    else:
        info["dbm"] = None

    return info


def get_wlan_status_mac() -> dict:
    output = subprocess.run(
        ["system_profiler", "SPAirPortDataType"], capture_output=True, text=True, timeout=10, **SUBPROCESS_FLAGS
    ).stdout

    info = {
        "ssid": None, "bssid": None, "signal": None, "rssi": None, "radio": None, "channel": None, "state": None,
        "description": "Wi-Fi", "band": None,
    }

    status_match = re.search(r"^\s*Status:\s*(.+?)\s*$", output, re.MULTILINE)
    if status_match:
        info["state"] = status_match.group(1)

    lines = output.splitlines()
    for i, line in enumerate(lines):
        if line.strip() != "Current Network Information:":
            continue

        # The next non-blank line is the connected SSID itself, as a bare
        # "<name>:" key one indent level deeper - everything indented
        # further than *that* line belongs to this network's details.
        for j in range(i + 1, len(lines)):
            if not lines[j].strip():
                continue
            ssid_indent = len(lines[j]) - len(lines[j].lstrip(" "))
            info["ssid"] = lines[j].strip().rstrip(":")

            for sub_line in lines[j + 1:]:
                if not sub_line.strip():
                    continue
                sub_indent = len(sub_line) - len(sub_line.lstrip(" "))
                if sub_indent <= ssid_indent:
                    break
                stripped = sub_line.strip()

                phy_match = re.match(r"PHY Mode:\s*(\S+)", stripped)
                if phy_match:
                    info["radio"] = phy_match.group(1)
                    continue
                channel_match = re.match(r"Channel:\s*(\d+)", stripped)
                if channel_match:
                    info["channel"] = channel_match.group(1)
                    continue
                signal_match = re.match(r"Signal\s*/\s*Noise:\s*(-?\d+)\s*dBm", stripped)
                if signal_match:
                    info["rssi"] = int(signal_match.group(1))
            break
        break

    info["band"] = band_for_channel(info["channel"])

    if info["rssi"] is not None:
        info["dbm"] = info["rssi"]
        info["signal"] = dbm_to_signal_percent(info["rssi"])
    else:
        info["dbm"] = None

    return info


def get_wlan_status() -> dict:
    return get_wlan_status_mac() if IS_MAC else get_wlan_status_windows()


def quality(dbm):
    """(label, tone) for a dBm reading."""
    if dbm is None:
        return "", "idle"
    if dbm >= -50:
        return "Excellent", "active"
    if dbm >= -60:
        return "Good", "active"
    if dbm >= -70:
        return "Fair", "done"
    return "Weak", "error"


def is_connected(info: dict) -> bool:
    state = (info.get("state") or "").lower()
    return "connected" in state and "disconnected" not in state


class WifiMonitorApp:
    def __init__(self, root: ctk.CTk):
        self.root = root
        root.title("WiFi Signal")
        root.geometry("1100x700")
        root.configure(fg_color=palette.bg)
        p = palette

        self.stop_event = threading.Event()
        self.worker_thread = None
        self.gui_queue = queue.Queue()
        self.history = []  # dBm readings, oldest first
        self.latest = {}

        page = ctk.CTkFrame(root, fg_color="transparent")
        page.pack(fill="both", expand=True, padx=32, pady=(24, 16))
        header, actions = ui.page_header(page, "signal", "WiFi Signal",
                                         "Live SSID, access point, signal strength and channel readout.")
        header.pack(fill="x")
        self.toggle_button = ui.outline_button(actions, "Pause", self.toggle, icon_name="stop", height=37, width=110)
        self.toggle_button.pack()

        hero = ui.card(page, corner_radius=14)
        hero.pack(fill="x", pady=(20, 0))
        hero.grid_columnconfigure(1, weight=1)
        left = ctk.CTkFrame(hero, fg_color="transparent")
        left.grid(row=0, column=0, sticky="nw", padx=(24, 12), pady=(20, 20))
        ctk.CTkLabel(left, text=ui.spaced("Connected to"), font=font(11, "bold"), text_color=p.accent_text,
                     height=15, anchor="w").pack(anchor="w")
        self.ssid_label = ctk.CTkLabel(left, text="Checking…", font=font(28, "bold"), text_color=p.text, height=36, anchor="w")
        self.ssid_label.pack(anchor="w", pady=(2, 0))
        self.adapter_label = ctk.CTkLabel(left, text="", font=font(14), text_color=p.text_muted, height=19, anchor="w")
        self.adapter_label.pack(anchor="w")
        reading = ctk.CTkFrame(left, fg_color="transparent")
        reading.pack(anchor="w", pady=(16, 0))
        self.dbm_label = ctk.CTkLabel(reading, text="—", font=font(44, "bold"), text_color=p.text, height=52)
        self.dbm_label.pack(side="left")
        ctk.CTkLabel(reading, text="dBm", font=font(17), text_color=p.text_muted, height=24).pack(side="left", padx=(6, 0), pady=(14, 0))
        self.quality_badge = ui.badge(reading, "", size=12)
        self.chart = tk.Canvas(hero, bg=p.surface, highlightthickness=0, bd=0, height=1)
        self.chart.grid(row=0, column=1, sticky="nsew", padx=(12, 22), pady=(18, 16))
        self.chart.bind("<Configure>", lambda e: self.draw_chart())

        tiles = ctk.CTkFrame(page, fg_color="transparent")
        tiles.pack(fill="x", pady=(15, 0))
        self.tiles = {}
        for index, (key, label, mono) in enumerate((
            ("bssid", "Access point (BSSID)", True), ("signal", "Signal strength", False),
            ("channel", "Channel", False), ("band", "Band", False),
            ("radio", "Radio type", False), ("state", "State", False),
        )):
            row, col = divmod(index, 3)
            tiles.grid_columnconfigure(col, weight=1, uniform="tile")
            tile = ui.card(tiles, height=72, corner_radius=12)
            tile.grid(row=row, column=col, sticky="ew", padx=(0 if col == 0 else 8, 0 if col == 2 else 8), pady=(0, 15))
            tile.pack_propagate(False)
            ctk.CTkLabel(tile, text=label, font=font(12), text_color=p.text_muted, height=16, anchor="w").pack(
                anchor="w", padx=18, pady=(12, 0))
            value = ctk.CTkLabel(tile, text="—", font=mono_font(17, "bold") if mono else font(18, "bold"),
                                 text_color=p.text, height=26, anchor="w")
            value.pack(anchor="w", padx=18, pady=(2, 0))
            self.tiles[key] = value

        self.status_var = ctk.StringVar(value="")
        ctk.CTkLabel(page, textvariable=self.status_var, font=font(12), text_color=p.text_faint, height=16,
                     anchor="w").pack(anchor="w", pady=(0, 0))

        self.root.after(200, self.poll_queue)
        self.start()

    # --- polling ---

    def start(self):
        self.stop_event = threading.Event()
        self.toggle_button.configure(text="Pause", image=ui.icon("stop", palette.text, 17, self.toggle_button))
        self.status_var.set(f"Updating every {POLL_SECONDS:g} s")
        self.worker_thread = threading.Thread(target=self.poll_loop, args=(self.stop_event, self.gui_queue), daemon=True)
        self.worker_thread.start()

    def stop(self):
        self.stop_event.set()
        self.toggle_button.configure(text="Resume", image=ui.icon("play", palette.text, 17, self.toggle_button))
        self.status_var.set("Paused")

    def toggle(self):
        if self.worker_thread is not None and self.worker_thread.is_alive() and not self.stop_event.is_set():
            self.stop()
        else:
            self.start()

    def poll_loop(self, stop_event: threading.Event, gui_queue: queue.Queue):
        while not stop_event.is_set():
            try:
                info = get_wlan_status()
                gui_queue.put(("update", info))
            except Exception as exc:
                gui_queue.put(("error", str(exc)))

            for _ in range(int(POLL_SECONDS * 10)):
                if stop_event.is_set():
                    return
                time.sleep(0.1)

    def poll_queue(self):
        try:
            while True:
                kind, payload = self.gui_queue.get_nowait()
                if kind == "update":
                    self.show(payload)
                elif kind == "error":
                    self.status_var.set(f"Error: {payload}")
        except queue.Empty:
            pass
        self.root.after(200, self.poll_queue)

    def show(self, info):
        p = palette
        self.latest = info
        connected = is_connected(info)
        dbm = info.get("dbm") if connected else None
        self.history.append(dbm)
        del self.history[:-HISTORY_POINTS]

        ui.update(self.ssid_label, text=(info.get("ssid") or "Wi-Fi") if connected else "Not connected")
        description = info.get("description") or ""
        ui.update(self.adapter_label, text=f"on {description}" if connected and description else "")
        ui.update(self.dbm_label, text=str(dbm).replace("-", "−") if dbm is not None else "—")
        label, tone = quality(dbm)
        if label:
            fill = {"active": p.secondary_soft, "done": p.accent_soft, "error": p.accent_soft}[tone]
            ui.update(self.quality_badge, text=f"\u2002{label}\u2002", fg_color=fill, text_color=ui.tone_color(tone))
            if not self.quality_badge.winfo_manager():
                self.quality_badge.pack(side="left", padx=(14, 0), pady=(14, 0))
        else:
            self.quality_badge.pack_forget()

        values = {
            "bssid": (info.get("bssid") or ("hidden by macOS" if IS_MAC else "—")).upper() if connected else "—",
            "signal": f"{info['signal']}%" if connected and info.get("signal") is not None else "—",
            "channel": str(info.get("channel") or "—") if connected else "—",
            "band": (info.get("band") or "—") if connected else "—",
            "radio": (info.get("radio") or "—") if connected else "—",
            "state": (info.get("state") or "—").capitalize(),
        }
        for key, value in values.items():
            ui.update(self.tiles[key], text=value)
        self.draw_chart()

    def draw_chart(self):
        p = palette
        c = self.chart
        c.delete("all")
        width, height = c.winfo_width(), c.winfo_height()
        if width < 50 or height < 50:
            return
        s = ui.scaling(c)
        label_font = (FONT_FAMILY, -round(11 * s))
        left, right, top, bottom = 40 * s, width - 4 * s, 8 * s, height - 18 * s
        low, high = -90, -30

        def y_for(dbm):
            dbm = max(low, min(high, dbm))
            return bottom - (dbm - low) / (high - low) * (bottom - top)

        for level in (-40, -50, -60, -70, -80):
            y = y_for(level)
            c.create_line(left, y, right, y, fill=p.divider)
            c.create_text(left - 8 * s, y, text=str(level).replace("-", "−"), anchor="e", fill=p.text_faint, font=label_font)
        c.create_text(right, height - 2 * s, text=f"last {int(HISTORY_POINTS * POLL_SECONDS // 60)} min", anchor="se",
                      fill=p.text_faint, font=label_font)

        step = (right - left) / max(1, HISTORY_POINTS - 1)
        offset = HISTORY_POINTS - len(self.history)
        segment = []
        segments = []
        for index, dbm in enumerate(self.history):
            if dbm is None:
                if segment:
                    segments.append(segment)
                segment = []
                continue
            segment.append((left + (offset + index) * step, y_for(dbm)))
        if segment:
            segments.append(segment)
        latest = self.history[-1] if self.history else None
        color = ui.tone_color(quality(latest)[1]) if latest is not None else p.dot_idle
        for points in segments:
            if len(points) >= 2:
                c.create_line(*[v for point in points for v in point], fill=color, width=max(2, 2 * s),
                              smooth=True, capstyle="round", joinstyle="round")
        if segments and segments[-1] and latest is not None:
            x, y = segments[-1][-1]
            r = 4.5 * s
            c.create_oval(x - r, y - r, x + r, y + r, fill=color, outline=p.surface, width=2 * s)
        if not any(len(points) for points in segments):
            c.create_text((left + right) / 2, (top + bottom) / 2, text="Signal history shows up here",
                          fill=p.text_faint, font=(FONT_FAMILY, -round(13 * s)))

    # --- launcher hooks ---

    def status_summary(self):
        running = self.worker_thread is not None and self.worker_thread.is_alive() and not self.stop_event.is_set()
        dbm = self.latest.get("dbm") if is_connected(self.latest) else None
        if running and dbm is not None:
            return ("active", f"{dbm} dBm now".replace("-", "−"))
        if running:
            return ("active", "Not connected")
        return ("idle", "Paused")


if __name__ == "__main__":
    ui.run_standalone(WifiMonitorApp)
