"""
WiFi Spectrum View
-------------------
Live occupancy chart of nearby WiFi networks plotted against frequency, with
reference channel markers for 2.4 GHz WiFi, 5 GHz WiFi, and Zigbee.

How it works:
- Windows: before each read, actively rescans via the WLAN API's WlanScan()
  call (wlanapi.dll) - the same call the WiFi flyout/settings UI triggers
  when you open it. Without this, `netsh wlan show networks` only reads
  whatever list Windows already has cached, which can go stale for minutes
  since background scanning is heavily throttled. Then runs
  `netsh wlan show networks mode=bssid` and parses every visible
  SSID/BSSID's channel and signal strength.
- macOS: uses the `airport` command-line tool's `-s` scan where it still
  exists - an undocumented private-framework tool that does a fresh
  over-the-air scan each call. Recent macOS has removed it, so otherwise
  falls back to the "Other Local Wi-Fi Networks" section of
  `system_profiler SPAirPortDataType`, which is slower and reflects
  macOS's most recent scan rather than forcing a new one. Newer macOS may
  also redact network names there; channel and signal still come through,
  which is all the chart needs.
- Plots each network as a bump centered on its channel's center frequency,
  height set by signal percentage, alongside light gridlines marking every
  standard 2.4 GHz or 5 GHz WiFi channel.
- This is NOT a true RF spectrum analyzer - a laptop WiFi adapter can only
  report per-network channel + signal, not raw power across frequency (that
  needs SDR hardware). It's an occupancy view, the same approach tools like
  WiFi Analyzer use.
- Zigbee (802.15.4) channels 11-26 are drawn as fixed dashed reference
  markers on the 2.4 GHz view for interference troubleshooting - they are
  NOT live readings. Detecting real Zigbee traffic needs a dedicated
  802.15.4 sniffer (e.g. a CC2531/CC2652 dongle), which a WiFi adapter
  cannot do.

Uses the vendored customtkinter package in vendor/ for its UI, plus the
rest of the Python standard library.
"""

import ctypes
import os
import re
import subprocess
import threading
import time
import queue

import tkinter as tk

import pandora_ui as ui
from pandora_theme import ctk, palette, font, FONT_FAMILY, IS_WINDOWS, IS_MAC, SUBPROCESS_FLAGS

POLL_SECONDS = 3.0
SCAN_SETTLE_SECONDS = 2.5  # time to let WlanScan() finish before reading results

# --- Channel/frequency tables -----------------------------------------

WIFI_24_CHANNELS = list(range(1, 14))  # 1-13; channel 14 is Japan-only/rare, omitted
WIFI_5_CHANNELS = [
    36, 40, 44, 48, 52, 56, 60, 64,
    100, 104, 108, 112, 116, 120, 124, 128, 132, 136, 140, 144,
    149, 153, 157, 161, 165,
]
ZIGBEE_CHANNELS = list(range(11, 27))  # 11-26, the worldwide 2.4 GHz Zigbee band

WIFI_24_WIDTH_MHZ = 22   # approx occupied bandwidth of a 20 MHz 2.4 GHz channel
WIFI_5_WIDTH_MHZ = 20    # conservative default; actual width (40/80/160) isn't reported by netsh
ZIGBEE_WIDTH_MHZ = 2     # 802.15.4 occupied bandwidth (channels are spaced 5 MHz apart)


def freq_24(channel: int) -> float:
    return 2412 + 5 * (channel - 1)


def freq_5(channel: int) -> float:
    return 5000 + 5 * channel


def freq_zigbee(channel: int) -> float:
    return 2405 + 5 * (channel - 11)


def channel_to_freq(channel: int):
    """Best-effort channel -> center frequency (MHz) for 2.4/5 GHz WiFi."""
    if 1 <= channel <= 13:
        return freq_24(channel), "2.4"
    if 36 <= channel <= 177:
        return freq_5(channel), "5"
    return None, None


COLOR_CYCLE = [
    "#8C7EF0", "#F4A93C", "#4FBE8B", "#E5695F", "#5BC0EB",
    "#F27BB5", "#B8E063", "#FFD166", "#6FD6C2", "#C9A7F5",
]


def color_for_key(key: str) -> str:
    return COLOR_CYCLE[sum(key.encode("utf-8", "ignore")) % len(COLOR_CYCLE)]


def signal_to_dbm(percent: int) -> int:
    return (percent // 2) - 100


def dbm_to_signal_percent(dbm: int) -> int:
    return max(0, min(100, (dbm + 100) * 2))


# --- Active scan trigger (Windows WLAN API) -------------------------------
# netsh only reads whatever network list Windows already has cached; it does
# not itself request a fresh over-the-air scan. Opening the WiFi flyout or
# Settings does, by calling WlanScan() - so we call the same API function
# ourselves rather than relying on the user having that window open.
#
# ctypes.WinDLL and ctypes.wintypes only exist on Windows - this whole block
# is skipped on macOS (its scan_networks_mac() does a fresh scan on every
# call anyway, so there's nothing to trigger there).

if IS_WINDOWS:
    from ctypes import wintypes

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_ulong),
            ("Data2", ctypes.c_ushort),
            ("Data3", ctypes.c_ushort),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _WLAN_INTERFACE_INFO(ctypes.Structure):
        _fields_ = [
            ("InterfaceGuid", _GUID),
            ("strInterfaceDescription", ctypes.c_wchar * 256),
            ("isState", ctypes.c_uint),
        ]

    class _WLAN_INTERFACE_INFO_LIST(ctypes.Structure):
        _fields_ = [
            ("dwNumberOfItems", ctypes.c_ulong),
            ("dwIndex", ctypes.c_ulong),
            ("InterfaceInfo", _WLAN_INTERFACE_INFO * 1),
        ]

    def trigger_active_scan() -> bool:
        try:
            wlanapi = ctypes.WinDLL("wlanapi.dll")
        except OSError:
            return False

        handle = wintypes.HANDLE()
        negotiated_version = ctypes.c_ulong()
        if wlanapi.WlanOpenHandle(2, None, ctypes.byref(negotiated_version), ctypes.byref(handle)) != 0:
            return False

        try:
            p_if_list = ctypes.POINTER(_WLAN_INTERFACE_INFO_LIST)()
            if wlanapi.WlanEnumInterfaces(handle, None, ctypes.byref(p_if_list)) != 0:
                return False
            try:
                if_list = p_if_list.contents
                if if_list.dwNumberOfItems == 0:
                    return False
                guid = if_list.InterfaceInfo[0].InterfaceGuid
                return wlanapi.WlanScan(handle, ctypes.byref(guid), None, None, None) == 0
            finally:
                wlanapi.WlanFreeMemory(p_if_list)
        finally:
            wlanapi.WlanCloseHandle(handle, None)
else:
    def trigger_active_scan() -> bool:
        return True  # macOS's airport -s does a fresh over-the-air scan on every call already


# --- Scanning ------------------------------------------------------------

def scan_networks_windows() -> list:
    output = subprocess.run(
        ["netsh", "wlan", "show", "networks", "mode=bssid"], capture_output=True, text=True, **SUBPROCESS_FLAGS
    ).stdout

    results = []
    current_ssid = None
    current = None

    for raw_line in output.splitlines():
        line = raw_line.rstrip()

        ssid_m = re.match(r"^SSID \d+\s*:\s*(.*)$", line)
        if ssid_m:
            current_ssid = ssid_m.group(1).strip() or "(hidden)"
            continue

        bssid_m = re.match(r"^\s+BSSID \d+\s*:\s*([0-9A-Fa-f:]{17})", line)
        if bssid_m:
            if current is not None and current["channel"] is not None:
                results.append(current)
            current = {"ssid": current_ssid, "bssid": bssid_m.group(1), "signal": None, "radio": None, "channel": None}
            continue

        if current is None:
            continue

        sig_m = re.match(r"^\s+Signal\s*:\s*(\d+)%", line)
        if sig_m:
            current["signal"] = int(sig_m.group(1))
            continue

        radio_m = re.match(r"^\s+Radio type\s*:\s*(.+)$", line)
        if radio_m:
            current["radio"] = radio_m.group(1).strip()
            continue

        chan_m = re.match(r"^\s+Channel\s*:\s*(\d+)", line)
        if chan_m:
            current["channel"] = int(chan_m.group(1))
            continue

    if current is not None and current["channel"] is not None:
        results.append(current)

    return results


# Undocumented/private tool Apple ships for WiFi diagnostics - no public,
# stdlib-reachable API gives a neighbor-network scan on macOS, so this (like
# many macOS sysadmin tools) relies on it despite the risk that some future
# macOS version moves or removes it.
AIRPORT_PATH = "/System/Library/PrivateFrameworks/Apple80211.framework/Versions/Current/Resources/airport"


def scan_networks_airport() -> list:
    output = subprocess.run(
        [AIRPORT_PATH, "-s"], capture_output=True, text=True, timeout=15, **SUBPROCESS_FLAGS
    ).stdout

    # Columns are space-aligned under a header, not delimited - SSIDs can
    # contain spaces, so parse from the right instead: BSSID/RSSI/CHANNEL
    # are fixed, unambiguous tokens, and everything before the BSSID is the
    # SSID (also skips the header line itself, which won't match this).
    entry_re = re.compile(
        r"^\s*(.*?)\s*([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})\s+(-?\d+)\s+([\d,]+)"
    )

    results = []
    for line in output.splitlines():
        match = entry_re.match(line)
        if not match:
            continue
        ssid, bssid, rssi_text, channel_text = match.groups()
        try:
            rssi = int(rssi_text)
            channel = int(channel_text.split(",")[0])
        except ValueError:
            continue
        results.append({
            "ssid": ssid.strip() or "(hidden)",
            "bssid": bssid.lower(),
            "signal": dbm_to_signal_percent(rssi),
            "radio": None,  # airport -s doesn't report a PHY-mode label per network
            "channel": channel,
        })

    return results


PROFILER_NETWORK_SECTIONS = ("Current Network Information:", "Other Local Wi-Fi Networks:")


def parse_profiler_networks(output: str) -> list:
    """Pulls every network out of `system_profiler SPAirPortDataType`'s
    "Current Network Information" and "Other Local Wi-Fi Networks" sections.
    Each section holds one "<name>:" line per network, with that network's
    "Key: value" fields indented one level deeper."""
    def indent_of(text):
        return len(text) - len(text.lstrip())

    lines = output.splitlines()
    found = []
    i = 0
    while i < len(lines):
        if lines[i].strip() not in PROFILER_NETWORK_SECTIONS:
            i += 1
            continue

        section_indent = indent_of(lines[i])
        name_indent = None
        current = None
        i += 1
        while i < len(lines):
            line = lines[i]
            if not line.strip():
                i += 1
                continue
            if indent_of(line) <= section_indent:
                break  # next section (re-checked by the outer loop)
            if name_indent is None:
                name_indent = indent_of(line)
            if indent_of(line) == name_indent:
                current = {"name": line.strip().rstrip(":"), "fields": {}}
                found.append(current)
            elif current is not None:
                key, _, value = line.strip().partition(":")
                current["fields"][key.strip()] = value.strip()
            i += 1

    results = []
    for index, network in enumerate(found):
        channel_match = re.match(r"(\d+)", network["fields"].get("Channel", ""))
        signal_match = re.match(r"(-?\d+)\s*dBm", network["fields"].get("Signal / Noise", ""))
        if not (channel_match and signal_match):
            continue
        results.append({
            "ssid": network["name"] or "(hidden)",
            # system_profiler doesn't report BSSIDs; this field only feeds
            # each network's chart color, so a per-entry key keeps colors
            # distinct even when macOS redacts several network names.
            "bssid": f"#{index}",
            "signal": dbm_to_signal_percent(int(signal_match.group(1))),
            "radio": network["fields"].get("PHY Mode") or None,
            "channel": int(channel_match.group(1)),
        })
    return results


def scan_networks_profiler() -> list:
    output = subprocess.run(
        ["system_profiler", "SPAirPortDataType"], capture_output=True, text=True, timeout=30, **SUBPROCESS_FLAGS
    ).stdout
    if not re.search(r"^\s*Status:", output, re.MULTILINE):
        raise RuntimeError("No Wi-Fi interface found on this Mac.")
    return parse_profiler_networks(output)


def scan_networks_mac() -> list:
    # airport gives a fresh scan but is gone from (or stubbed out on) recent
    # macOS; system_profiler is slower and reports macOS's most recent scan
    # rather than forcing a new one, but is still there.
    if os.path.isfile(AIRPORT_PATH):
        networks = scan_networks_airport()
        if networks:
            return networks
    return scan_networks_profiler()


def scan_networks() -> list:
    return scan_networks_mac() if IS_MAC else scan_networks_windows()


# --- App -------------------------------------------------------------

class WifiSpectrumViewApp:
    def __init__(self, root: ctk.CTk):
        self.root = root
        root.title("WiFi Spectrum")
        root.geometry("1200x760")
        root.configure(fg_color=palette.bg)
        p = palette

        self.gui_queue = queue.Queue()
        self.stop_event = threading.Event()
        self.worker_thread = None
        self.networks = []  # last scan results
        self.band = ctk.StringVar(value="2.4")
        self.show_zigbee = ctk.BooleanVar(value=True)

        page = ctk.CTkFrame(root, fg_color="transparent")
        page.pack(fill="both", expand=True, padx=32, pady=(24, 16))
        header, actions = ui.page_header(
            page, "spectrum", "WiFi Spectrum",
            "Channel occupancy from visible networks - an occupancy view, not a true RF sweep.",
        )
        header.pack(fill="x")
        self.start_button = ui.primary_button(actions, "Start", self.start, icon_name="play", height=37, width=100)
        self.start_button.pack(side="left")
        self.stop_button = ui.secondary_button(actions, "Stop", self.stop, icon_name="stop", height=37, width=96,
                                               state="disabled")
        self.stop_button.pack(side="left", padx=(10, 0))

        controls = ui.card(page)
        controls.pack(fill="x", pady=(20, 0))
        controls.grid_columnconfigure(2, weight=1)
        ui.field_label(controls, "Band (GHz)").grid(row=0, column=0, sticky="w", padx=(18, 0), pady=(11, 2))
        ctk.CTkSegmentedButton(
            controls, values=["2.4", "5"], variable=self.band, command=lambda _v: self.on_band_change(),
            font=font(13, "bold"), height=28, width=120, corner_radius=6, dynamic_resizing=False,
            fg_color=p.surface_alt, selected_color=p.accent, selected_hover_color=p.accent_hover,
            unselected_color=p.surface_alt, unselected_hover_color=p.border, text_color=p.text,
        ).grid(row=1, column=0, sticky="w", padx=(18, 0), pady=(0, 12))
        self.zigbee_check = ctk.CTkCheckBox(
            controls, text="Zigbee channel markers (11-26)", variable=self.show_zigbee, font=font(13),
            text_color=p.text, checkbox_width=20, checkbox_height=20, corner_radius=5, command=self.redraw,
        )
        self.zigbee_check.grid(row=0, column=1, rowspan=2, sticky="w", padx=(24, 0))

        status = ctk.CTkFrame(controls, fg_color="transparent")
        status.grid(row=0, column=2, rowspan=2, sticky="ew", padx=(24, 22))
        self.status_var = ctk.StringVar(value="Press Start to scan")
        ctk.CTkLabel(status, textvariable=self.status_var, font=font(13), text_color=p.text_muted, height=17,
                     anchor="w").pack(fill="x")
        self.progress_bar = ctk.CTkProgressBar(status, mode="determinate", height=6, progress_color=p.accent,
                                               fg_color=p.surface_alt)
        self.progress_bar.pack(fill="x", pady=(9, 0))
        self.progress_bar.set(0)

        body = ctk.CTkFrame(page, fg_color="transparent")
        body.pack(fill="both", expand=True, pady=(15, 0))
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(0, weight=1)

        canvas_card = ui.card(body, corner_radius=12)
        canvas_card.grid(row=0, column=0, sticky="nsew")
        self.canvas = tk.Canvas(canvas_card, bg=p.surface, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True, padx=14, pady=14)
        self.canvas.bind("<Configure>", lambda e: self.redraw())
        self.canvas.bind("<Motion>", self.on_canvas_motion)
        self.canvas.bind("<Leave>", self.on_canvas_leave)

        self._plot_state = None
        self._last_mouse_xy = None

        list_card = ui.card(body, width=300, corner_radius=12)
        list_card.grid(row=0, column=1, sticky="nsew", padx=(16, 0))
        list_card.pack_propagate(False)
        self.list_title = ctk.CTkLabel(list_card, text=ui.spaced("Networks"), font=font(11, "bold"),
                                       text_color=p.text_faint, height=15, anchor="w")
        self.list_title.pack(anchor="w", padx=20, pady=(16, 6))
        self.list_frame = ctk.CTkScrollableFrame(list_card, fg_color=p.surface, corner_radius=0,
                                                 scrollbar_button_color=p.border)
        self.list_frame.pack(fill="both", expand=True, padx=(10, 4), pady=(0, 10))

        self.root.after(150, self.poll_queue)
        self._update_zigbee_check_state()
        self.refresh_list()

    def on_band_change(self):
        self.redraw()
        self.refresh_list()

    def status_summary(self):
        if self.worker_thread is not None and self.worker_thread.is_alive() and not self.stop_event.is_set():
            return ("active", f"{len(self.networks)} networks visible" if self.networks else "Scanning…")
        if self.networks:
            return ("done", f"Last: {len(self.networks)} networks")
        return ("idle", "Idle")

    def _update_zigbee_check_state(self):
        self.zigbee_check.configure(state="normal" if self.band.get() == "2.4" else "disabled")

    # --- worker lifecycle ---

    def start(self):
        self.stop_event = threading.Event()
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.status_var.set("Scanning...")
        self.progress_bar.configure(mode="indeterminate")
        self.progress_bar.start()

        self.worker_thread = threading.Thread(
            target=self.poll_loop,
            args=(self.stop_event, self.gui_queue),
            daemon=True,
        )
        self.worker_thread.start()

    def stop(self):
        self.stop_event.set()
        self.status_var.set("Stopped.")
        self.start_button.configure(state="normal")
        self.stop_button.configure(state="disabled")
        self.progress_bar.stop()
        self.progress_bar.configure(mode="determinate")
        self.progress_bar.set(0)

    def poll_loop(self, stop_event: threading.Event, gui_queue: queue.Queue):
        # Only Windows needs a settle delay after trigger_active_scan() - on
        # macOS, scan_networks_mac() already blocks until its own fresh scan
        # completes, so there's nothing separate to wait on.
        settle_seconds = SCAN_SETTLE_SECONDS if IS_WINDOWS else 0.0

        while not stop_event.is_set():
            scanned = trigger_active_scan()

            for _ in range(int(settle_seconds * 10)):
                if stop_event.is_set():
                    return
                time.sleep(0.1)

            try:
                networks = scan_networks()
                gui_queue.put(("scan", {"networks": networks, "scanned": scanned}))
            except Exception as exc:
                gui_queue.put(("error", str(exc)))

            remaining = max(0.0, POLL_SECONDS - settle_seconds)
            for _ in range(int(remaining * 10)):
                if stop_event.is_set():
                    return
                time.sleep(0.1)

    def poll_queue(self):
        try:
            while True:
                kind, payload = self.gui_queue.get_nowait()
                if kind == "scan":
                    networks = payload["networks"]
                    self.networks = networks
                    n_24 = sum(1 for n in networks if channel_to_freq(n["channel"])[1] == "2.4")
                    n_5 = sum(1 for n in networks if channel_to_freq(n["channel"])[1] == "5")
                    rescan_note = "" if payload["scanned"] else "  ·  couldn't force a rescan, showing cached list"
                    self.status_var.set(
                        f"{len(networks)} network(s) visible ({n_24} on 2.4 GHz, {n_5} on 5 GHz) "
                        f"- last scan {time.strftime('%H:%M:%S')}{rescan_note}"
                    )
                    self.redraw()
                    self.refresh_list()
                elif kind == "error":
                    self.status_var.set(f"Error: {payload}")
        except queue.Empty:
            pass
        self.root.after(200, self.poll_queue)

    # --- list panel ---

    def refresh_list(self):
        p = palette
        band = self.band.get()
        entries = [n for n in self.networks if channel_to_freq(n["channel"])[1] == band]
        entries.sort(key=lambda n: n["signal"] or 0, reverse=True)
        ui.update(self.list_title, text=ui.spaced(f"{band} GHz networks") + (f"\u2009\u2009·\u2009\u2009{len(entries)}" if entries else ""))

        rows = []
        for n in entries:
            dbm = signal_to_dbm(n["signal"]) if n["signal"] is not None else None
            detail = f"ch {n['channel']}" + (f"  ·  {dbm} dBm".replace("-", "−") if dbm is not None else "")
            if n["radio"]:
                detail += f"  ·  {n['radio']}"
            rows.append((color_for_key(n["ssid"] + n["bssid"]), n["ssid"] or "(hidden network)",
                         p.text if n["ssid"] else p.text_muted, detail))
        empty = None if entries else ("Nothing yet - press Start." if not self.networks else f"No {band} GHz networks visible.")
        if (rows, empty) == getattr(self, "_list_shown", None):
            return
        self._list_shown = (rows, empty)

        # Rows are kept and relabelled between scans; only a change in how
        # many networks there are adds or removes any (rebuilding the whole
        # list every scan made it visibly repaint row by row).
        widgets = getattr(self, "_list_rows", [])
        if empty is not None or len(widgets) != len(rows):
            for widget in self.list_frame.winfo_children():
                widget.destroy()
            widgets = []
            if empty is not None:
                ctk.CTkLabel(self.list_frame, text=empty, font=font(13), text_color=p.text_faint,
                             height=20).pack(anchor="w", padx=10, pady=6)
            for index in range(len(rows)):
                if index:
                    ctk.CTkFrame(self.list_frame, fg_color=p.divider, height=1, corner_radius=0).pack(fill="x", padx=10)
                row = ctk.CTkFrame(self.list_frame, fg_color="transparent", height=44)
                row.pack(fill="x")
                row.pack_propagate(False)
                swatch = ctk.CTkFrame(row, width=10, height=10, corner_radius=3)
                swatch.place(x=10, rely=0.5, anchor="w")
                name = ctk.CTkLabel(row, text="", font=font(13, "bold"), height=17, anchor="w")
                name.place(x=30, rely=0.3, anchor="w")
                info = ctk.CTkLabel(row, text="", font=font(12), text_color=p.text_muted, height=16, anchor="w")
                info.place(x=30, rely=0.72, anchor="w")
                widgets.append((swatch, name, info))
            self._list_rows = widgets
        for (swatch, name, info), (color, ssid, ssid_color, detail) in zip(widgets, rows):
            ui.update(swatch, fg_color=color)
            ui.update(name, text=ssid, text_color=ssid_color)
            ui.update(info, text=detail)

    # --- chart drawing ---

    def redraw(self):
        self._update_zigbee_check_state()
        self.canvas.delete("all")
        self._plot_state = None

        canvas_w = self.canvas.winfo_width() or 800
        canvas_h = self.canvas.winfo_height() or 400
        if canvas_w < 10 or canvas_h < 10:
            return

        band = self.band.get()
        margin_l, margin_r, margin_t, margin_b = 44, 20, 16, 34
        plot_w = canvas_w - margin_l - margin_r
        plot_h = canvas_h - margin_t - margin_b
        base_y = margin_t + plot_h

        if band == "2.4":
            channels = WIFI_24_CHANNELS
            freq_fn = freq_24
            width_mhz = WIFI_24_WIDTH_MHZ
            freq_min, freq_max = 2400, 2485
        else:
            channels = WIFI_5_CHANNELS
            freq_fn = freq_5
            width_mhz = WIFI_5_WIDTH_MHZ
            freq_min, freq_max = 5150, 5835

        def to_x(freq_mhz):
            return margin_l + (freq_mhz - freq_min) / (freq_max - freq_min) * plot_w

        def to_y(percent):
            return base_y - (percent / 100.0) * plot_h

        # y gridlines (signal %)
        for pct in (0, 25, 50, 75, 100):
            y = to_y(pct)
            self.canvas.create_line(margin_l, y, canvas_w - margin_r, y, fill=palette.border, width=1)
            self.canvas.create_text(
                margin_l - 6, y, text=str(pct), fill=palette.text_muted, anchor="e", font=(FONT_FAMILY, 8)
            )

        # WiFi channel gridlines + labels
        for ch in channels:
            freq = freq_fn(ch)
            x = to_x(freq)
            self.canvas.create_line(x, margin_t, x, base_y, fill=palette.border, width=1)
            self.canvas.create_text(
                x, base_y + 10, text=str(ch), fill=palette.text_muted, anchor="n", font=(FONT_FAMILY, 8)
            )
        self.canvas.create_text(
            canvas_w - margin_r, margin_t - 4, text="WiFi channel", fill=palette.text_muted,
            anchor="ne", font=(FONT_FAMILY, 8),
        )

        # Zigbee reference markers (2.4 GHz only)
        if band == "2.4" and self.show_zigbee.get():
            for ch in ZIGBEE_CHANNELS:
                freq = freq_zigbee(ch)
                if freq < freq_min or freq > freq_max:
                    continue
                x = to_x(freq)
                self.canvas.create_line(
                    x, margin_t, x, base_y, fill=palette.accent_secondary, width=1, dash=(3, 3)
                )
                self.canvas.create_text(
                    x, margin_t - 2, text=f"Z{ch}", fill=palette.accent_secondary, anchor="s", font=(FONT_FAMILY, 7)
                )

        # network bumps
        entries = [n for n in self.networks if channel_to_freq(n["channel"])[1] == band]
        hit_entries = []
        for n in entries:
            freq, _ = channel_to_freq(n["channel"])
            signal = n["signal"] or 0
            color = color_for_key(n["ssid"] + n["bssid"])
            self._draw_bump(to_x, to_y, base_y, freq, width_mhz, signal, color)
            hit_entries.append((n, freq, signal))

        self._plot_state = {
            "freq_min": freq_min,
            "freq_max": freq_max,
            "margin_l": margin_l,
            "plot_w": plot_w,
            "base_y": base_y,
            "to_y": to_y,
            "width_mhz": width_mhz,
            "entries": hit_entries,
            "canvas_w": canvas_w,
            "canvas_h": canvas_h,
        }

        if not entries:
            self.canvas.create_text(
                (margin_l + canvas_w - margin_r) / 2, (margin_t + base_y) / 2,
                text="No networks visible on this band" if self.networks or self.worker_thread else "Press Start to scan",
                fill=palette.text_muted, font=(FONT_FAMILY, 11),
            )

        if self._last_mouse_xy is not None:
            self._update_tooltip_at(*self._last_mouse_xy)

    def _draw_bump(self, to_x, to_y, base_y, center_freq, width_mhz, signal_pct, color):
        steps = 16
        points = []
        for i in range(-steps, steps + 1):
            t = i / steps  # -1 .. 1
            freq = center_freq + t * width_mhz
            shape = max(0.0, 1 - t * t)  # parabolic bump, 0 at edges
            pct = signal_pct * shape
            points.extend((to_x(freq), to_y(pct)))

        self.canvas.create_line(*points, fill=color, width=2, smooth=True, splinesteps=12)

        base_points = [to_x(center_freq - width_mhz), base_y] + points + [to_x(center_freq + width_mhz), base_y]
        self.canvas.create_polygon(*base_points, fill=color, outline="", stipple="gray25")

    # --- hover tooltip ---

    def on_canvas_motion(self, event):
        self._last_mouse_xy = (event.x, event.y)
        self._update_tooltip_at(event.x, event.y)

    def _update_tooltip_at(self, x, y):
        state = self._plot_state
        if not state or state["plot_w"] <= 0:
            self.hide_tooltip()
            return

        freq_at_x = state["freq_min"] + (x - state["margin_l"]) / state["plot_w"] * (
            state["freq_max"] - state["freq_min"]
        )
        width_mhz = state["width_mhz"]
        base_y = state["base_y"]
        to_y = state["to_y"]

        matches = []
        for n, freq, signal in state["entries"]:
            t = (freq_at_x - freq) / width_mhz
            if -1 <= t <= 1:
                pct = signal * (1 - t * t)
                y_curve = to_y(pct)
                if y_curve <= y <= base_y:
                    matches.append((n, pct))

        if not matches:
            self.hide_tooltip()
            return

        matches.sort(key=lambda m: m[1], reverse=True)

        max_shown = 6
        lines = []
        for n, _pct in matches[:max_shown]:
            dbm = signal_to_dbm(n["signal"]) if n["signal"] is not None else None
            detail = f"ch {n['channel']} - {n['signal']}%" + (f" ({dbm} dBm)" if dbm is not None else "")
            if len(matches) == 1 and n["radio"]:
                detail += f"  ·  {n['radio']}"
            lines.append((n["ssid"], True))
            lines.append((detail, False))
        if len(matches) > max_shown:
            lines.append((f"+{len(matches) - max_shown} more", False))

        self.show_tooltip(x, y, lines, state["canvas_w"], state["canvas_h"])

    def on_canvas_leave(self, event):
        self._last_mouse_xy = None
        self.hide_tooltip()

    def hide_tooltip(self):
        self.canvas.delete("tooltip")

    def show_tooltip(self, x, y, lines, canvas_w, canvas_h):
        self.canvas.delete("tooltip")
        pad = 6
        line_h = 13
        total_h = len(lines) * line_h + pad * 2

        box_x = x + 14
        box_y = y - total_h - 10
        if box_y < pad:
            box_y = y + 14
        box_y = max(pad, min(box_y, canvas_h - total_h - pad))

        text_ids = []
        for i, (text, bold) in enumerate(lines):
            weight = "bold" if bold else "normal"
            tid = self.canvas.create_text(
                box_x + pad, box_y + pad + i * line_h, text=text, anchor="nw",
                fill=palette.text, font=(FONT_FAMILY, 9, weight), tags="tooltip",
            )
            text_ids.append(tid)

        bbox = self.canvas.bbox("tooltip")
        if not bbox:
            return
        x0, y0, x1, y1 = bbox

        if x1 + pad > canvas_w:
            shift = (x - 14) - (x1 + pad)
            self.canvas.move("tooltip", shift, 0)
            bbox = self.canvas.bbox("tooltip")
            x0, y0, x1, y1 = bbox

        rect = self.canvas.create_rectangle(
            x0 - pad, y0 - pad, x1 + pad, y1 + pad,
            fill=palette.surface_alt, outline=palette.border, tags="tooltip",
        )
        self.canvas.tag_lower(rect, text_ids[0])


if __name__ == "__main__":
    ui.run_standalone(WifiSpectrumViewApp)
