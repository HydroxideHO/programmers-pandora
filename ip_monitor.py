"""
IP Address Monitor
-------------------
Simple GUI tool that watches a specific IP address until it comes online,
then shows its current MAC address. You give it an IP, it tells you the MAC.

How it works:
- Repeatedly pings the target IP (this forces the OS to populate its ARP
  cache with the IP<->MAC mapping, even if the target blocks ICMP echo
  replies but still answers ARP).
- Reads the system ARP table (`arp -a`) and looks for the target IP.
- When found, shows the MAC (and its manufacturer, if the Network Scanner
  has already looked that one up) - plus a popup if you're on another page.
- ARP only works for devices on your local subnet, so if the target IP
  isn't in your local /24, a warning is shown before starting.

Uses the vendored customtkinter package in vendor/ for its UI, plus the
rest of the Python standard library (no scapy/npcap needed). Works on
Windows and macOS - `ping`/`arp` are both present on each, just with
different flags and output formats, which this handles per-platform.
"""

import ipaddress
import re
import socket
import subprocess
import threading
import time
import queue

from tkinter import messagebox
import pandora_ui as ui
from pandora_theme import IS_MAC, SUBPROCESS_FLAGS

PING_TIMEOUT_MS = 300
POLL_PAUSE_SECONDS = 2


def normalize_mac(mac: str) -> str:
    # Split on separators and re-pad each octet rather than just stripping
    # punctuation, since macOS's arp -a omits leading zeros on octets (e.g.
    # "8:0:20:1:2:3") - stripping alone would misjudge how many hex digits
    # there are and skip normalizing those.
    parts = re.split(r"[:-]", mac.strip())
    if len(parts) == 6 and all(re.fullmatch(r"[0-9a-fA-F]{1,2}", p) for p in parts):
        return ":".join(p.zfill(2).lower() for p in parts)
    return mac


def is_valid_ip(ip: str) -> bool:
    try:
        ipaddress.ip_address(ip)
        return True
    except ValueError:
        return False


def get_local_subnet_prefix() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    finally:
        s.close()
    return ".".join(ip.split(".")[:3])


def ping(ip: str) -> None:
    # -n/-w (count/timeout-ms) on Windows vs -c/-W (count/timeout-ms) on
    # macOS - both happen to take the timeout in milliseconds, just under
    # different flags.
    if IS_MAC:
        cmd = ["ping", "-c", "1", "-W", str(PING_TIMEOUT_MS), ip]
    else:
        cmd = ["ping", "-n", "1", "-w", str(PING_TIMEOUT_MS), ip]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **SUBPROCESS_FLAGS)


def get_arp_table() -> dict:
    output = subprocess.run(["arp", "-a"], capture_output=True, text=True, **SUBPROCESS_FLAGS).stdout

    mapping = {}
    if IS_MAC:
        # e.g. "? (192.168.1.1) at ac:de:48:0:11:22 on en0 ifscope [ethernet]"
        # (unresolved entries show "(incomplete)" instead of a MAC, which
        # this pattern simply won't match, same as skipping them).
        entry_re = re.compile(
            r"\((\d{1,3}(?:\.\d{1,3}){3})\)\s+at\s+([0-9a-fA-F]{1,2}(?::[0-9a-fA-F]{1,2}){5})"
        )
        for match in entry_re.finditer(output):
            mapping[match.group(1)] = normalize_mac(match.group(2))
    else:
        ip_re = re.compile(r"^(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})$")
        mac_re = re.compile(r"^([0-9a-fA-F]{2}-){5}[0-9a-fA-F]{2}$")
        for line in output.splitlines():
            parts = line.split()
            if len(parts) >= 2 and ip_re.match(parts[0]) and mac_re.match(parts[1]):
                mapping[parts[0]] = normalize_mac(parts[1])

    return mapping


def cached_vendor(mac: str) -> str:
    """The manufacturer for a MAC if the Network Scanner already knows it -
    no online lookup from here."""
    try:
        import network_scanner
        oui = mac.replace(":", "")[:6].lower()
        return network_scanner.LOCAL_OUI_VENDORS.get(oui) or network_scanner.load_vendor_cache().get(oui, "")
    except Exception:
        return ""


class IpMonitorApp(ui.WatchPage):
    icon_name = "target"
    title = "IP Monitor"
    subtitle = "Wait for an IP to come online, then see the MAC behind it."
    field = "IP address"
    placeholder = "e.g. 192.168.1.120"
    hint = f"Pings every {POLL_PAUSE_SECONDS} s, then checks the ARP table"
    activity_key = "watch-ip"
    found_label = "MAC address"

    def __init__(self, root):
        root.title("IP Monitor")
        root.geometry("1100x700")
        super().__init__(root)

    def validate(self, ip):
        if not is_valid_ip(ip):
            messagebox.showerror("Invalid IP", "Enter a valid IP address, e.g. 192.168.1.1")
            return None
        try:
            prefix = get_local_subnet_prefix()
        except OSError:
            prefix = None
        if prefix and not ip.startswith(prefix + "."):
            proceed = messagebox.askyesno(
                "Different subnet",
                f"{ip} doesn't look like it's on your local network ({prefix}.0/24).\n\n"
                "ARP only reports MAC addresses for devices on your local subnet, so this "
                "may never resolve, or may show the MAC of your gateway instead.\n\n"
                "Start anyway?",
            )
            if not proceed:
                return None
        return ip

    def scan_loop(self, target_ip: str, stop_event, gui_queue: queue.Queue):
        while not stop_event.is_set():
            ping(target_ip)
            if stop_event.is_set():
                return

            arp = get_arp_table()
            if target_ip in arp:
                gui_queue.put(("found", (target_ip, arp[target_ip])))
                return

            gui_queue.put(("check", f"Pinged {target_ip} - no answer yet"))
            for _ in range(POLL_PAUSE_SECONDS * 10):
                if stop_event.is_set():
                    return
                time.sleep(0.1)

    def found_rows(self, ip, mac):
        rows = [("IP address", ip), ("MAC address", mac.upper())]
        vendor = cached_vendor(mac)
        if vendor:
            rows.append(("Maker", vendor if len(vendor) <= 22 else vendor[:21] + "…"))
        return rows

    def next_steps(self, ip, mac):
        return [
            ("Copy MAC address", "copy", lambda: self.copy(mac.upper(), "MAC address")),
            ("Scan its network", "search", lambda: ui.open_tool("network_scanner", search=ip, scan="1")),
        ]

    def prefill(self, ip=None, start=None, **_ignored):
        if ip and not (self.worker_thread is not None and self.worker_thread.is_alive()):
            self.entry.configure(state="normal")
            self.entry.delete(0, "end")
            self.entry.insert(0, ip)
            if start:
                self.start()


if __name__ == "__main__":
    ui.run_standalone(IpMonitorApp)
