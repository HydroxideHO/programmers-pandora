"""
MAC Address Network Monitor
----------------------------
Simple GUI tool that scans your local subnet until a specific MAC address
comes online, then shows its current IP address in a success popup.

How it works:
- Repeatedly pings every host in your local /24 subnet (this forces the OS
  to populate its ARP cache with IP<->MAC mappings, even if the target
  blocks ICMP echo replies).
- Reads the system ARP table (`arp -a`) and looks for the target MAC.
- When found, shows the IP it was given - plus a popup if you're on another
  page.

Uses the vendored customtkinter package in vendor/ for its UI, plus the
rest of the Python standard library (no scapy/npcap needed). Works on
Windows and macOS - `ping`/`arp` are both present on each, just with
different flags and output formats, which this handles per-platform.
"""

import re
import socket
import subprocess
import threading
import time
import queue
from concurrent.futures import ThreadPoolExecutor

from tkinter import messagebox
import pandora_ui as ui
from pandora_theme import IS_MAC, SUBPROCESS_FLAGS

PING_TIMEOUT_MS = 300
MAX_WORKERS = 100
SWEEP_PAUSE_SECONDS = 2


def normalize_mac(mac: str) -> str:
    # Split on separators and re-pad each octet rather than just stripping
    # punctuation, since macOS's arp -a omits leading zeros on octets (e.g.
    # "8:0:20:1:2:3") - stripping alone would under-count hex digits and
    # fail to match against a properly zero-padded target MAC.
    parts = re.split(r"[:-]", mac.strip())
    if len(parts) == 6 and all(re.fullmatch(r"[0-9a-fA-F]{1,2}", p) for p in parts):
        return "".join(p.zfill(2).lower() for p in parts)
    return re.sub(r"[^0-9a-fA-F]", "", mac).lower()


def is_valid_mac(mac: str) -> bool:
    return len(normalize_mac(mac)) == 12


def get_local_subnet_prefix() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    finally:
        s.close()
    return ".".join(ip.split(".")[:3])


def ping(ip: str) -> None:
    if IS_MAC:
        cmd = ["ping", "-c", "1", "-W", str(PING_TIMEOUT_MS), ip]
    else:
        cmd = ["ping", "-n", "1", "-w", str(PING_TIMEOUT_MS), ip]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **SUBPROCESS_FLAGS)


def sweep_subnet(prefix: str) -> None:
    targets = [f"{prefix}.{i}" for i in range(1, 255)]
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        list(pool.map(ping, targets))


def get_arp_table() -> dict:
    output = subprocess.run(["arp", "-a"], capture_output=True, text=True, **SUBPROCESS_FLAGS).stdout

    mapping = {}
    if IS_MAC:
        # e.g. "? (192.168.1.1) at ac:de:48:0:11:22 on en0 ifscope [ethernet]"
        entry_re = re.compile(
            r"\((\d{1,3}(?:\.\d{1,3}){3})\)\s+at\s+([0-9a-fA-F]{1,2}(?::[0-9a-fA-F]{1,2}){5})"
        )
        for match in entry_re.finditer(output):
            mapping[normalize_mac(match.group(2))] = match.group(1)
    else:
        ip_re = re.compile(r"^(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})$")
        mac_re = re.compile(r"^([0-9a-fA-F]{2}-){5}[0-9a-fA-F]{2}$")
        for line in output.splitlines():
            parts = line.split()
            if len(parts) >= 2 and ip_re.match(parts[0]) and mac_re.match(parts[1]):
                mapping[normalize_mac(parts[1])] = parts[0]

    return mapping


class MacMonitorApp(ui.WatchPage):
    icon_name = "tag"
    title = "MAC Monitor"
    subtitle = "Wait for a MAC to join your subnet, then see the IP it was given."
    field = "MAC address"
    placeholder = "e.g. AA:BB:CC:DD:EE:FF"
    hint = "Pings your whole /24, then checks the ARP table"
    activity_key = "watch-mac"
    found_label = "IP address"

    def __init__(self, root):
        root.title("MAC Monitor")
        root.geometry("1100x700")
        super().__init__(root)

    def validate(self, mac):
        if not is_valid_mac(mac):
            messagebox.showerror("Invalid MAC", "Enter a valid MAC address, e.g. AA:BB:CC:DD:EE:FF")
            return None
        return normalize_mac(mac)

    def scan_loop(self, target_mac: str, stop_event, gui_queue: queue.Queue):
        try:
            prefix = get_local_subnet_prefix()
        except OSError:
            gui_queue.put(("error", "Could not determine local network. Are you connected?"))
            return

        while not stop_event.is_set():
            sweep_subnet(prefix)
            if stop_event.is_set():
                return

            arp = get_arp_table()
            if target_mac in arp:
                gui_queue.put(("found", (target_mac, arp[target_mac])))
                return

            gui_queue.put(("check", f"Swept {prefix}.0/24 - not there yet"))
            for _ in range(SWEEP_PAUSE_SECONDS * 10):
                if stop_event.is_set():
                    return
                time.sleep(0.1)

    def found_rows(self, mac, ip):
        return [("MAC address", self.display_mac(mac)), ("IP address", ip)]

    def next_steps(self, mac, ip):
        return [
            ("Copy IP address", "copy", lambda: self.copy(ip, "IP address")),
            ("Watch this IP", "eye", lambda: ui.open_tool("ip_monitor", ip=ip)),
        ]

    @staticmethod
    def display_mac(mac):
        clean = mac.replace(":", "").upper()
        return ":".join(clean[i:i + 2] for i in range(0, 12, 2)) if len(clean) == 12 else mac.upper()

    def prefill(self, mac=None, start=None, **_ignored):
        if mac and not (self.worker_thread is not None and self.worker_thread.is_alive()):
            self.entry.configure(state="normal")
            self.entry.delete(0, "end")
            self.entry.insert(0, mac)
            if start:
                self.start()


if __name__ == "__main__":
    ui.run_standalone(MacMonitorApp)
