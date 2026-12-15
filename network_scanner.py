"""
Network Scanner
----------------
GUI tool that scans a chosen network adapter's subnet (or a custom subnet
you type in) and lists every device that responds, with its IP, MAC,
hostname, and manufacturer.

How it works:
- Reads `ipconfig /all` (Windows) or `ifconfig`/`networksetup` (macOS) to
  list your network adapters and their IPv4 address/subnet mask.
- Pick an adapter (auto-fills its subnet as CIDR) or type your own CIDR.
- Pings every host in that subnet to populate the OS ARP cache, then reads
  the ARP table (`arp -a`) to map IP -> MAC for anything that answered.
  Each device appears in the table immediately once found.
- Hostname, manufacturer, and web-server checks then run at the same time
  in the background, filling in each device's row as results come in
  rather than waiting for everything to finish.
- Reverse-DNS resolves each IP for a hostname (best effort; many devices
  won't have one).
- Looks up each MAC's manufacturer from a small built-in table of common
  vendor prefixes; anything not in that table is looked up online via the
  free api.macvendors.com service (requires internet; sends that MAC to a
  third-party service). Successful online lookups are cached to
  vendor_cache.json next to this script, so the same manufacturer prefix
  is never looked up online twice.
- Probes each device on common web ports (80, 443, 8080, 8443) to flag
  ones that look like they're hosting a web page (e.g. router/printer/
  camera admin UIs), plus a few ports that say what a device is (Android
  TV pairing, Google Cast, RTSP cameras, SSH...). The "Web pages" chip
  filters the results down to devices with a web page.
- For each device with a web server, reads the page's <title> (from the
  same URL double-clicking the row opens) into the Web Page column, so you
  can see what you're about to open. Certificate checks are skipped since
  device admin pages are almost always self-signed.
- Remembers each subnet's last scan (scan_history.json), so the next scan
  can mark devices that are new or gone since, and when each was first seen.
- Click a device for its details and next steps (watch its IP, read an
  Android TV's public key, open its web page); Export CSV saves the list.

Uses the vendored customtkinter package in vendor/ for its UI, plus the
rest of the Python standard library. Works on Windows and macOS.
"""

import html
import http.client
import ipaddress
import json
import os
import queue
import re
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

import csv
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox
from concurrent.futures import ThreadPoolExecutor, as_completed

import pandora_ui as ui
from pandora_theme import ctk, palette, font, mono_font, FONT_FAMILY, STATE_DIR, IS_MAC, SUBPROCESS_FLAGS

PING_TIMEOUT_MS = 300
MAX_WORKERS = 100
MAX_HOSTS = 1024
VENDOR_API_URL = "https://api.macvendors.com/{}"
VENDOR_API_TIMEOUT = 2
VENDOR_REQUEST_DELAY = 1.1  # stay under the free API's ~1 req/sec rate limit
VENDOR_RATE_LIMIT_RETRY_DELAY = 2.0
VENDOR_CACHE_FILE = os.path.join(STATE_DIR, "vendor_cache.json")
WEB_PORTS = (80, 443, 8080, 8443)
# Also probed, since they say what a device is: SSH/Telnet, RTSP cameras,
# MQTT, Android TV remote/pairing, and Google Cast.
PROBE_PORTS = WEB_PORTS + (22, 23, 554, 1883, 6466, 6467, 8008, 8009)
WEB_CHECK_TIMEOUT = 0.5
HISTORY_FILE = os.path.join(STATE_DIR, "scan_history.json")

# Small set of high-confidence prefixes seen constantly on dev/home networks
# (mostly virtualization). Anything else falls through to the online API.
LOCAL_OUI_VENDORS = {
    "005056": "VMware",
    "000c29": "VMware",
    "080027": "Oracle VirtualBox",
    "00155d": "Microsoft Hyper-V",
    "b827eb": "Raspberry Pi Foundation",
    "dca632": "Raspberry Pi Foundation",
    "e45f01": "Raspberry Pi Foundation",
}


def normalize_mac(mac: str) -> str:
    # Split on separators and re-pad each octet rather than just stripping
    # punctuation, since macOS's arp -a omits leading zeros on octets (e.g.
    # "8:0:20:1:2:3") - stripping alone would misjudge how many hex digits
    # there are and skip normalizing those.
    parts = re.split(r"[:-]", mac.strip())
    if len(parts) == 6 and all(re.fullmatch(r"[0-9a-fA-F]{1,2}", p) for p in parts):
        return ":".join(p.zfill(2).lower() for p in parts)
    return mac


def _hex_netmask_to_dotted(hex_mask: str) -> str:
    value = int(hex_mask, 16)
    return ".".join(str((value >> shift) & 0xFF) for shift in (24, 16, 8, 0))


def _mac_hardware_port_names() -> dict:
    """Maps device names (en0, en1, ...) to their friendly macOS hardware
    port names (Wi-Fi, Ethernet, ...), the same role Windows' "Ethernet
    adapter Ethernet"/"Wireless LAN adapter Wi-Fi" headers serve."""
    output = subprocess.run(
        ["networksetup", "-listallhardwareports"], capture_output=True, text=True, **SUBPROCESS_FLAGS
    ).stdout

    names = {}
    pending_port = None
    for line in output.splitlines():
        port_match = re.match(r"Hardware Port:\s*(.+)$", line)
        if port_match:
            pending_port = port_match.group(1).strip()
            continue
        device_match = re.match(r"Device:\s*(\S+)$", line)
        if device_match and pending_port:
            names[device_match.group(1)] = pending_port
            pending_port = None
    return names


def get_adapters_mac() -> list:
    output = subprocess.run(["ifconfig"], capture_output=True, text=True, **SUBPROCESS_FLAGS).stdout
    hardware_names = _mac_hardware_port_names()

    iface_re = re.compile(r"^(\S+):\s+flags=", re.MULTILINE)
    headers = list(iface_re.finditer(output))

    adapters = []
    for i, header in enumerate(headers):
        device = header.group(1)
        if device == "lo0":
            continue
        start = header.end()
        end = headers[i + 1].start() if i + 1 < len(headers) else len(output)
        block = output[start:end]

        inet_match = re.search(r"\binet (\d{1,3}(?:\.\d{1,3}){3}) netmask (0x[0-9a-fA-F]+)", block)
        if not inet_match:
            continue
        ether_match = re.search(r"\bether ([0-9a-fA-F:]{11,17})", block)

        adapters.append({
            "name": hardware_names.get(device, device),
            "ip": inet_match.group(1),
            "mask": _hex_netmask_to_dotted(inet_match.group(2)),
            "description": hardware_names.get(device, device),
            "gateway": _mac_interface_router(device),
            "mac": normalize_mac(ether_match.group(1)) if ether_match else "",
        })

    return adapters


def _mac_interface_router(device: str) -> str:
    try:
        output = subprocess.run(
            ["ipconfig", "getoption", device, "router"], capture_output=True, text=True, timeout=3, **SUBPROCESS_FLAGS
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return output if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", output) else ""


def get_adapters_windows() -> list:
    output = subprocess.run(
        ["ipconfig", "/all"], capture_output=True, text=True, **SUBPROCESS_FLAGS
    ).stdout

    header_re = re.compile(r"^(\S.*adapter.*):\s*$", re.MULTILINE)
    headers = list(header_re.finditer(output))

    adapters = []
    for i, header in enumerate(headers):
        start = header.end()
        end = headers[i + 1].start() if i + 1 < len(headers) else len(output)
        block = output[start:end]

        ip_match = re.search(r"IPv4 Address[.\s]*:\s*([\d.]+)", block)
        mask_match = re.search(r"Subnet Mask[.\s]*:\s*([\d.]+)", block)
        if not (ip_match and mask_match):
            continue

        description_match = re.search(r"Description[.\s]*:\s*(.+?)\s*$", block, re.MULTILINE)
        # The gateway line may list an IPv6 address first, with the IPv4 one
        # on a continuation line below it.
        gateway_match = re.search(
            r"Default Gateway[.\s]*:(?:\s*[0-9a-fA-F:%.]*[:%][0-9a-fA-F:%]*)*\s*(\d{1,3}(?:\.\d{1,3}){3})", block
        )
        physical_match = re.search(r"Physical Address[.\s]*:\s*([0-9A-Fa-f]{2}(?:-[0-9A-Fa-f]{2}){5})", block)

        adapters.append({
            "name": header.group(1).strip(),
            "ip": ip_match.group(1),
            "mask": mask_match.group(1),
            "description": description_match.group(1) if description_match else "",
            "gateway": gateway_match.group(1) if gateway_match else "",
            "mac": normalize_mac(physical_match.group(1)) if physical_match else "",
        })

    return adapters


def get_adapters() -> list:
    return get_adapters_mac() if IS_MAC else get_adapters_windows()


def unscannable_reason(adapter: dict):
    """Why scanning this adapter's network could never find anything, or
    None if it's a real network worth offering."""
    ip = ipaddress.ip_address(adapter["ip"])
    network = ipaddress.ip_network(f"{adapter['ip']}/{adapter['mask']}", strict=False)
    if ip.is_link_local:
        # Windows makes up a 169.254 address when no router hands one out -
        # e.g. Tailscale while it's disconnected, or Npcap's loopback adapter.
        return "no network"
    if ip.is_loopback:
        return "loopback"
    if network.prefixlen >= 31:
        # e.g. Tailscale while connected (a lone 100.x.x.x/32) or other VPNs.
        return "single-address link"
    return None


ETHERNET_ADAPTER_RE = re.compile(r"^Ethernet adapter Ethernet(\s+\d+)?$")
WIFI_ADAPTER_RE = re.compile(r"^Wireless LAN adapter Wi-Fi(\s+\d+)?$")


def default_adapter_index(adapters: list) -> int:
    if IS_MAC:
        for i, adapter in enumerate(adapters):
            if "Ethernet" in adapter["name"]:
                return i
        for i, adapter in enumerate(adapters):
            if adapter["name"] == "Wi-Fi":
                return i
        return 0

    for i, adapter in enumerate(adapters):
        if ETHERNET_ADAPTER_RE.match(adapter["name"]):
            return i
    for i, adapter in enumerate(adapters):
        if WIFI_ADAPTER_RE.match(adapter["name"]):
            return i
    return 0


def ping(ip: str) -> bool:
    if IS_MAC:
        cmd = ["ping", "-c", "1", "-W", str(PING_TIMEOUT_MS), ip]
    else:
        cmd = ["ping", "-n", "1", "-w", str(PING_TIMEOUT_MS), ip]
    result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **SUBPROCESS_FLAGS)
    return result.returncode == 0


def sweep_subnet(hosts: list, gui_queue) -> dict:
    results = {}
    total = len(hosts)
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(ping, ip): ip for ip in hosts}
        for completed, future in enumerate(as_completed(futures), start=1):
            ip = futures[future]
            results[ip] = future.result()
            gui_queue.put(("progress", ("Pinging hosts", completed, total)))
    return results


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


def resolve_hostname(ip: str) -> str:
    try:
        return socket.gethostbyaddr(ip)[0]
    except (socket.herror, socket.gaierror, OSError):
        return ""


def resolve_hostnames(ips: list, gui_queue) -> None:
    total = len(ips)
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(resolve_hostname, ip): ip for ip in ips}
        for completed, future in enumerate(as_completed(futures), start=1):
            ip = futures[future]
            gui_queue.put(("field", (ip, "hostname", future.result())))
            gui_queue.put(("progress", ("Resolving hostnames", completed, total)))


def check_port_open(ip: str, port: int) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=WEB_CHECK_TIMEOUT):
            return True
    except OSError:
        return False


TITLE_FETCH_TIMEOUT = 4
TITLE_MAX_BYTES = 65536  # <title> is in <head>; no need to download whole pages
TITLE_MAX_LENGTH = 80
TITLE_MAX_REDIRECT_HOPS = 2
TITLE_UNREADABLE = "(couldn't read page)"
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
META_CHARSET_RE = re.compile(rb"""<meta[^>]+charset=["']?([\w-]+)""", re.IGNORECASE)
# Device UIs often land on a stub page that just forwards to the real one,
# either with <meta http-equiv="refresh"> or a one-line script.
REDIRECT_RES = [
    re.compile(r"""<meta[^>]+http-equiv=["']?refresh["']?[^>]+url=["']?([^"'>\s]+)""", re.IGNORECASE),
    re.compile(r"""(?:window\.|document\.|top\.)?location(?:\.href)?\s*=\s*["']([^"']+)["']"""),
    re.compile(r"""location\.(?:replace|assign)\(\s*["']([^"']+)["']"""),
]


def _title_tls_context() -> ssl.SSLContext:
    # Device admin pages are almost always self-signed, and older devices
    # use ciphers/key sizes modern defaults reject - but this only reads a
    # page title and sends nothing, so accept whatever they offer.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
    try:
        context.set_ciphers("DEFAULT:@SECLEVEL=0")
        context.minimum_version = ssl.TLSVersion.TLSv1
    except (ssl.SSLError, ValueError):
        pass
    return context


def _decode_page(body: bytes, header_charset) -> str:
    meta_match = META_CHARSET_RE.search(body)
    candidates = [header_charset, meta_match.group(1).decode("ascii") if meta_match else None, "utf-8"]
    for charset in candidates:
        if not charset:
            continue
        try:
            return body.decode(charset)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("cp1252", errors="replace")  # undeclared legacy pages are usually Windows-1252


def _read_page(url: str, context: ssl.SSLContext):
    """Returns (status, final_url, text). Error statuses are returned, not
    raised, since login/error pages still often have a useful title."""
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Programmer's Pandora)"})
    try:
        resp = urllib.request.urlopen(request, timeout=TITLE_FETCH_TIMEOUT, context=context)
    except urllib.error.HTTPError as exc:
        resp = exc
    with resp:
        status = getattr(resp, "status", None) or resp.code
        try:
            body = resp.read(TITLE_MAX_BYTES)
        except http.client.IncompleteRead as exc:  # device closed the connection early
            body = exc.partial
        return status, resp.url, _decode_page(body, resp.headers.get_content_charset())


def fetch_page(url: str):
    """Returns (status, title) for the page at url, following stub pages
    that only forward elsewhere. title is "" if the page has none and
    "(no title, HTTP n)" for an untitled error page; status is None (and
    title TITLE_UNREADABLE) if the page couldn't be fetched at all."""
    context = _title_tls_context()
    status = None
    try:
        for _ in range(TITLE_MAX_REDIRECT_HOPS + 1):
            status, final_url, text = _read_page(url, context)
            match = TITLE_RE.search(text)
            title = " ".join(html.unescape(match.group(1)).split()) if match else ""
            if title:
                return status, title[:TITLE_MAX_LENGTH]
            target = next((m.group(1) for regex in REDIRECT_RES if (m := regex.search(text))), None)
            if not target:
                break
            url = urllib.parse.urljoin(final_url, html.unescape(target))
    except (OSError, ValueError, http.client.HTTPException):
        return None, TITLE_UNREADABLE

    return status, (f"(no title, HTTP {status})" if status and status >= 400 else "")


def fetch_page_title(url: str) -> str:
    return fetch_page(url)[1]


# A login prompt (401/403) is still the device's web page; any other error
# status (e.g. a Chromecast's 404 on 8443) means there's no page to open.
USABLE_PAGE_STATUSES = (401, 403)


def probe_web_page(ip: str, ports: list):
    """Tries each open web port's URL and returns (url, title) for the first
    that serves a real page, or (None, None) if every one returns an error.
    Plain http comes first: a device that wants https redirects there itself,
    and going straight to https lands on a self-signed certificate warning
    (or, on some devices, a different page than the one they meant to show)."""
    unreadable = None
    for url in web_url_candidates(ip, ports):
        status, title = fetch_page(url)
        if status is None:
            unreadable = unreadable or url  # maybe TLS the browser can still open
        elif status < 400 or status in USABLE_PAGE_STATUSES:
            return url, title
    return (unreadable, TITLE_UNREADABLE) if unreadable else (None, None)


def resolve_web_servers(ips: list, gui_queue) -> None:
    pending_ports = {ip: set(PROBE_PORTS) for ip in ips}
    open_ports = {ip: [] for ip in ips}
    pairs = [(ip, port) for ip in ips for port in PROBE_PORTS]
    total = len(ips)
    devices_done = 0

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(check_port_open, ip, port): (ip, port) for ip, port in pairs}
        for future in as_completed(futures):
            ip, port = futures[future]
            if future.result():
                open_ports[ip].append(port)
            pending_ports[ip].discard(port)
            if not pending_ports[ip]:
                devices_done += 1
                ports = sorted(open_ports[ip])
                gui_queue.put(("field", (ip, "ports", ports)))
                gui_queue.put(("field", (ip, "web", [port for port in ports if port in WEB_PORTS])))
                gui_queue.put(("progress", ("Checking open ports", devices_done, total)))

    # Find the URL that actually serves each device's page - the one
    # double-clicking the row opens - and read its <title> for the table.
    web_ports = {ip: [port for port in ports if port in WEB_PORTS] for ip, ports in open_ports.items()}
    web_ports = {ip: ports for ip, ports in web_ports.items() if ports}
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(probe_web_page, ip, ports): ip for ip, ports in web_ports.items()}
        for completed, future in enumerate(as_completed(futures), start=1):
            ip = futures[future]
            url, title = future.result()
            if url:
                gui_queue.put(("field", (ip, "url", url)))
                gui_queue.put(("field", (ip, "title", title)))
            else:
                gui_queue.put(("field", (ip, "web", [])))
            gui_queue.put(("progress", ("Reading web pages", completed, len(web_ports))))


WEB_URL_ORDER = ((80, "http://{ip}"), (443, "https://{ip}"), (8080, "http://{ip}:8080"), (8443, "https://{ip}:8443"))


def web_url_candidates(ip: str, ports: list) -> list:
    return [template.format(ip=ip) for port, template in WEB_URL_ORDER if port in ports]


def build_web_url(ip: str, ports: list):
    candidates = web_url_candidates(ip, ports)
    return candidates[0] if candidates else None


def device_web_url(ip: str, device: dict):
    """The URL the scan found serving this device's page (falling back to
    the first open web port while that check is still running)."""
    if not device or not device.get("web"):
        return None
    return device.get("url") or build_web_url(ip, device["web"])


def lookup_vendor_online(mac: str) -> str:
    try:
        with urllib.request.urlopen(VENDOR_API_URL.format(mac), timeout=VENDOR_API_TIMEOUT) as resp:
            return resp.read().decode("utf-8", errors="ignore").strip()
    except urllib.error.HTTPError as exc:
        if exc.code != 429:
            return ""
    except OSError:
        return ""

    # Rate-limited: wait once and retry before giving up on this device.
    time.sleep(VENDOR_RATE_LIMIT_RETRY_DELAY)
    try:
        with urllib.request.urlopen(VENDOR_API_URL.format(mac), timeout=VENDOR_API_TIMEOUT) as resp:
            return resp.read().decode("utf-8", errors="ignore").strip()
    except OSError:
        return ""


def load_vendor_cache() -> dict:
    try:
        with open(VENDOR_CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_vendor_cache(cache: dict) -> None:
    try:
        with open(VENDOR_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2, sort_keys=True)
    except OSError:
        pass


def resolve_vendors(ip_by_mac: dict, gui_queue) -> None:
    macs_by_oui = {}
    unique_ouis = []
    for mac in ip_by_mac:
        oui = mac.replace(":", "")[:6]
        if oui not in macs_by_oui:
            unique_ouis.append(oui)
        macs_by_oui.setdefault(oui, []).append(mac)

    disk_cache = load_vendor_cache()
    to_look_up = [
        oui for oui in unique_ouis if oui not in LOCAL_OUI_VENDORS and oui not in disk_cache
    ]
    total = len(to_look_up)

    looked_up = 0
    cache_dirty = False
    for oui in unique_ouis:
        if oui in LOCAL_OUI_VENDORS:
            vendor = LOCAL_OUI_VENDORS[oui]
        elif oui in disk_cache:
            vendor = disk_cache[oui]
        else:
            if looked_up > 0:
                time.sleep(VENDOR_REQUEST_DELAY)
            looked_up += 1
            gui_queue.put(("progress", ("Looking up manufacturers", looked_up, total)))

            vendor = lookup_vendor_online(macs_by_oui[oui][0])
            if vendor:
                disk_cache[oui] = vendor
                cache_dirty = True

        for mac in macs_by_oui[oui]:
            gui_queue.put(("field", (ip_by_mac[mac], "vendor", vendor)))

    if cache_dirty:
        save_vendor_cache(disk_cache)


def subnet_for_adapter(adapter: dict) -> ipaddress.IPv4Network:
    """The subnet to scan for an adapter: its whole network, or the /24 this
    PC is in when that network is too big to sweep at once."""
    network = ipaddress.ip_network(f"{adapter['ip']}/{adapter['mask']}", strict=False)
    if network.num_addresses - 2 > MAX_HOSTS:
        network = ipaddress.ip_network(f"{adapter['ip']}/24", strict=False)
    return network


def adapter_label(adapter: dict) -> str:
    """e.g. "Wi-Fi · Intel Wi-Fi 7 BE201" for the adapter picker."""
    name = re.sub(r"^(?:Wireless LAN|Ethernet|Unknown) adapter\s+", "", adapter["name"])
    description = re.sub(r"\((?:R|TM)\)", "", adapter.get("description") or "").strip()
    description = re.sub(r"\s+\d+MHz$", "", description)
    label = f"{name} · {description}" if description and description != name else name
    return label if len(label) <= 40 else label[:39] + "…"


# --- scan history ---

def load_history() -> dict:
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            history = json.load(f)
        return history if isinstance(history, dict) else {}
    except (OSError, ValueError):
        return {}


def save_history(history: dict) -> None:
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history, f, indent=1)
    except OSError:
        pass


def last_scan(subnet):
    """The saved result of the last finished scan of `subnet` (a CIDR
    string), or None."""
    if not subnet:
        return None
    record = load_history().get(str(subnet))
    return record if record and "devices" in record else None


def device_type(ip: str, device: dict, gateway: str = "") -> str:
    """A short guess at what a device is, from what it answered on."""
    ports = set(device.get("ports") or [])
    if device.get("self"):
        return "This PC"
    if gateway and ip == gateway:
        return "Gateway"
    if ports & {6466, 6467}:
        return "Android TV"
    if ports & {8008, 8009}:
        return "Cast device"
    if 554 in ports:
        return "Camera / NVR"
    if 1883 in ports:
        return "MQTT broker"
    return ""


def vendor_group(vendor: str) -> str:
    """Manufacturer name without the legal suffixes, for the filter chips:
    "Sonos, Inc." -> "Sonos"."""
    name = re.sub(r"[,.]", " ", vendor or "")
    words = [w for w in name.split() if w.lower() not in {
        "inc", "llc", "ltd", "corp", "corporation", "co", "company", "limited", "gmbh", "ag", "sa", "plc",
        "technologies", "technology", "electronics", "international", "communications",
    }]
    return " ".join(words[:2])


SORT_KEYS = {
    "ip": lambda ip, d: ipaddress.ip_address(ip),
    "device": lambda ip, d: ((d["hostname"] or d["vendor"] or "~").lower(), ipaddress.ip_address(ip)),
    "mac": lambda ip, d: d["mac"] or "",
    "web": lambda ip, d: (not d["web"], (d["title"] or "").lower()),
}


def round_rect(canvas, x0, y0, x1, y1, r, **kwargs):
    """A rounded rectangle on a Tk canvas (as a smoothed polygon)."""
    r = min(r, (x1 - x0) / 2, (y1 - y0) / 2)
    points = [
        x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1,
        x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0,
    ]
    return canvas.create_polygon(points, smooth=True, **kwargs)


_font_cache = {}


def _measure_font(font_spec):
    if font_spec not in _font_cache:
        _font_cache[font_spec] = tkfont.Font(font=font_spec)
    return _font_cache[font_spec]


class DeviceTable:
    """The device list: a canvas-drawn table (two-line rows with badges,
    which ttk's Treeview can't do), sortable by its column headings."""

    COLUMNS = (("ip", "IP address"), ("device", "Device"), ("mac", "MAC address"), ("web", "Web page"))
    ROW_HEIGHT = 44
    HEADER_HEIGHT = 34

    def __init__(self, parent, app):
        self.app = app
        self.rows = []
        self.hover_row = None
        self.palette = palette
        p = palette

        self.frame = ctk.CTkFrame(parent, fg_color="transparent")
        self.frame.grid_columnconfigure(0, weight=1)
        self.frame.grid_rowconfigure(1, weight=1)
        self.header = tk.Canvas(self.frame, bg=p.surface, highlightthickness=0, bd=0)
        self.header.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.canvas = tk.Canvas(self.frame, bg=p.surface, highlightthickness=0, bd=0)
        self.canvas.grid(row=1, column=0, sticky="nsew")
        self.scrollbar = ctk.CTkScrollbar(self.frame, orientation="vertical", command=self.canvas.yview,
                                          fg_color=p.surface, button_color=p.border, width=12)
        self.scrollbar.grid(row=1, column=1, sticky="ns", padx=(0, 6))
        self.canvas.configure(yscrollcommand=self.on_scroll)
        self.footer = ctk.CTkLabel(self.frame, text="", font=font(12), text_color=p.text_faint, height=24)
        self.footer.grid(row=2, column=0, columnspan=2, sticky="ew")

        self.canvas.bind("<Configure>", lambda e: self.draw())
        self.header.bind("<Configure>", lambda e: self.draw_header())
        self.header.bind("<Button-1>", self.on_header_click)
        self.canvas.bind("<Button-1>", self.on_click)
        self.canvas.bind("<Double-1>", self.on_double_click)
        self.canvas.bind("<Button-3>", self.on_right_click)
        if IS_MAC:
            self.canvas.bind("<Button-2>", self.on_right_click)
        self.canvas.bind("<Motion>", self.on_motion)
        self.canvas.bind("<Leave>", lambda e: self.set_hover(None))
        for widget in (self.canvas, self.header):
            widget.bind("<MouseWheel>", self.on_wheel)
            widget.bind("<Button-4>", lambda e: self.canvas.yview_scroll(-3, "units"))
            widget.bind("<Button-5>", lambda e: self.canvas.yview_scroll(3, "units"))

    # sizes are in logical pixels; Tk wants real ones
    def s(self, value):
        return value * ui.scaling(self.frame)

    def tk_font(self, size, weight="normal", mono=False):
        family = mono_font(size).cget("family") if mono else FONT_FAMILY
        return (family, -round(self.s(size)), weight)

    COLUMN_GAP = 28   # space between the widest value in a column and the next column
    WEB_COLUMN = 150  # the most room a web-page pill gets

    def web_label(self, device):
        if not device["web"]:
            return None
        title = device["title"]
        label = title if title and not title.startswith("(") else f"Port {device['web'][0]}"
        return self.fit(label, self.s(self.WEB_COLUMN - 40), self.tk_font(11, "bold")) + " ↗"

    def column_x(self, width):
        """The IP, MAC and web columns are as wide as the widest value
        they're showing (or their heading) plus a gap; the device name gets
        whatever is left."""
        left, right = self.s(44), width - self.s(14)
        gap = self.s(self.COLUMN_GAP)
        heading = _measure_font(self.tk_font(11, "bold"))

        def heading_width(label):
            return heading.measure(ui.spaced(label)) + self.s(22)  # room for the sort chevron

        devices = self.app.devices
        ips = [ip for ip in self.rows if ip in devices]
        mono_ip = _measure_font(self.tk_font(14, mono=True))
        ip_width = max([mono_ip.measure(ip) for ip in ips] + [heading_width("IP address")]) + gap
        mac_width = max(_measure_font(self.tk_font(13, mono=True)).measure("00:00:00:00:00:00"),
                        heading_width("MAC address")) + gap
        badge = _measure_font(self.tk_font(11, "bold"))
        pills = [badge.measure(label) + self.s(16) for label in (self.web_label(devices[ip]) for ip in ips) if label]
        web_width = min(max(pills + [heading_width("Web page")]), self.s(self.WEB_COLUMN))
        web = right - web_width
        mac = web - mac_width
        return {"ip": left, "device": left + ip_width, "mac": mac, "web": web}

    def set_rows(self, ips):
        self.rows = ips
        self.draw()

    # --- drawing ---

    def draw_header(self):
        p = self.palette
        c = self.header
        c.delete("all")
        width = c.winfo_width()
        height = self.s(self.HEADER_HEIGHT)
        c.configure(height=height)
        xs = self.column_x(width)
        self.header_hits = []
        for key, label in self.COLUMNS:
            item = c.create_text(xs[key], height / 2, text=ui.spaced(label), anchor="w",
                                 fill=p.text_faint, font=self.tk_font(11, "bold"))
            x0, y0, x1, y1 = c.bbox(item)
            if key == self.app.sort_column:
                # Chevron: pointing down for ascending, up for descending.
                cx, cy, w = x1 + self.s(12), height / 2, self.s(4)
                dy = -w / 2 if self.app.sort_reverse else w / 2
                c.create_line(cx - w, cy - dy, cx, cy + dy, cx + w, cy - dy, fill=p.accent_text,
                              width=max(1.5, self.s(1.8)), capstyle="round", joinstyle="round")
                x1 = cx + w
            self.header_hits.append((x0 - 6, x1 + 6, key))
        c.create_line(0, height - 1, width, height - 1, fill=p.divider)

    def draw(self):
        p = self.palette
        c = self.canvas
        c.delete("all")
        width = c.winfo_width()
        if width <= 1:
            return
        self.draw_header()
        xs = self.column_x(width)
        row_h = self.s(self.ROW_HEIGHT)
        devices = self.app.devices
        selected = self.app.selected_ip
        mono15, mono14 = self.tk_font(14, mono=True), self.tk_font(13, mono=True)
        bold15, small13, badge12 = self.tk_font(14, "bold"), self.tk_font(12), self.tk_font(11, "bold")

        for index, ip in enumerate(self.rows):
            device = devices[ip]
            top = index * row_h
            mid = top + row_h / 2
            if ip == selected or index == self.hover_row:
                round_rect(c, self.s(6), top + self.s(2), width - self.s(6), top + row_h - self.s(2), self.s(8),
                           fill=p.surface_alt if ip == selected else p.secondary_soft, outline="")
                if ip == selected:
                    round_rect(c, self.s(6), top + self.s(9), self.s(9), top + row_h - self.s(9), self.s(1.5),
                               fill=p.accent, outline="")
            elif index and self.rows[index - 1] != selected and index - 1 != self.hover_row:
                c.create_line(self.s(14), top, width - self.s(14), top, fill=p.divider)

            r = self.s(3.5)
            c.create_oval(self.s(22) - r, mid - r, self.s(22) + r, mid + r, fill=p.success, outline="")
            c.create_text(xs["ip"], mid, text=ip, anchor="w", fill=p.text, font=mono15)

            primary = device["hostname"] or device["vendor"] or "Unknown device"
            secondary = device["vendor"] if device["hostname"] else ("" if device["vendor"] else "manufacturer unknown")
            name_y = mid - self.s(8) if secondary else mid
            badges = self.app.badges_for(ip)
            badge_room = sum(_measure_font(badge12).measure(text) + self.s(22) for text, _tone in badges)
            gap = self.s(self.COLUMN_GAP)
            room = xs["mac"] - xs["device"] - gap - badge_room
            item = c.create_text(xs["device"], name_y, text=self.fit(primary, room, bold15),
                                 anchor="w", fill=p.text if (device["hostname"] or device["vendor"]) else p.text_muted,
                                 font=bold15)
            x = c.bbox(item)[2] + self.s(12)
            for text, tone in badges:
                x = self.pill(c, x, name_y, text, tone, badge12) + self.s(6)
            if secondary:
                c.create_text(xs["device"], mid + self.s(8), text=self.fit(secondary, xs["mac"] - xs["device"] - gap, small13),
                              anchor="w", fill=p.text_muted, font=small13)

            c.create_text(xs["mac"], mid, text=(device["mac"] or "").upper(), anchor="w", fill=p.text_muted, font=mono14)

            label = self.web_label(device)
            if label:
                self.pill(c, xs["web"], mid, label, "secondary", badge12)
            else:
                c.create_text(xs["web"], mid, text="—", anchor="w", fill=p.text_faint, font=small13)

        c.configure(scrollregion=(0, 0, width, max(len(self.rows) * row_h, 1)))
        self.update_footer()

    def fit(self, text, max_width, font_spec):
        """Shortens text with an ellipsis to fit max_width pixels."""
        measure = _measure_font(font_spec)
        if measure.measure(text) <= max_width:
            return text
        while text and measure.measure(text + "…") > max_width:
            text = text[:-1]
        return text.rstrip() + "…"

    def pill(self, c, x, y, text, tone, font_spec):
        p = self.palette
        fill, color = (p.accent_soft, p.accent_text) if tone == "accent" else (p.secondary_soft, p.secondary)
        item = c.create_text(x + self.s(8), y, text=text, anchor="w", fill=color, font=font_spec)
        x0, y0, x1, y1 = c.bbox(item)
        bg = round_rect(c, x, y - self.s(10), x1 + self.s(8), y + self.s(10), self.s(6), fill=fill, outline="")
        c.tag_lower(bg, item)
        return x1 + self.s(8)

    def update_footer(self):
        total = len(self.rows)
        hint = "double-click a row to open its web page · right-click to copy"
        if total and self.canvas.winfo_height() > 1:
            top, bottom = self.canvas.yview()
            below = int(round((1 - bottom) * total))
            if below > 0:
                hint = f"{below} more · {hint}"
        self.footer.configure(text=hint if total else "")

    # --- events ---

    def on_scroll(self, first, last):
        self.scrollbar.set(first, last)
        self.update_footer()

    def on_wheel(self, event):
        self.canvas.yview_scroll(int(-event.delta / (1 if IS_MAC else 40)), "units")

    def row_at(self, y):
        index = int(self.canvas.canvasy(y) // self.s(self.ROW_HEIGHT))
        return index if 0 <= index < len(self.rows) else None

    def on_motion(self, event):
        self.set_hover(self.row_at(event.y))

    def set_hover(self, index):
        if index != self.hover_row:
            self.hover_row = index
            self.canvas.configure(cursor="hand2" if index is not None else "")
            self.draw()

    def on_click(self, event):
        index = self.row_at(event.y)
        if index is not None:
            self.app.select(self.rows[index])

    def on_double_click(self, event):
        index = self.row_at(event.y)
        if index is not None:
            self.app.open_web_page(self.rows[index])

    def on_right_click(self, event):
        index = self.row_at(event.y)
        if index is not None:
            self.app.select(self.rows[index])
            self.app.show_row_menu(self.rows[index], event)

    def on_header_click(self, event):
        for x0, x1, key in getattr(self, "header_hits", []):
            if x0 <= event.x <= x1:
                self.app.sort_by(key)
                return


class NetworkScannerApp:
    def __init__(self, root: ctk.CTk):
        self.root = root
        root.title("Network Scanner")
        root.geometry("1280x820")
        root.minsize(1000, 640)
        root.configure(fg_color=palette.bg)
        p = palette

        self.adapters = []
        self.adapter_labels = []
        self.devices = {}
        self.previous = None  # last saved scan of the subnet being scanned
        self.gateway = ""
        self.sort_column = "ip"
        self.sort_reverse = False
        self.chip = "all"
        self.selected_ip = None
        self.scanning = False
        self.scan_started = 0.0
        self.scan_network = None
        self.progress = 0.0
        self.result_note = None
        self.gui_queue = queue.Queue()
        self.refresh_pending = False
        self.search_var = ctk.StringVar()
        self.search_var.trace_add("write", lambda *args: self.on_search_changed())

        page = ctk.CTkFrame(root, fg_color="transparent")
        page.pack(fill="both", expand=True, padx=32, pady=(24, 16))

        header, actions = ui.page_header(page, "search", "Network Scanner",
                                         "Every device on the subnet, with hostname, manufacturer and web page.")
        header.pack(fill="x")
        self.export_button = ui.outline_button(actions, "Export CSV", self.export_csv, icon_name="download",
                                               height=37, width=134)
        self.export_button.pack()

        # Adapter / subnet / progress / scan
        controls = ui.card(page)
        controls.pack(fill="x", pady=(20, 0))
        controls.grid_columnconfigure(2, weight=1)
        ui.field_label(controls, "Adapter").grid(row=0, column=0, sticky="w", padx=(18, 0), pady=(11, 2))
        self.adapter_menu = ctk.CTkOptionMenu(
            controls, values=[""], command=self.on_adapter_selected, width=230, height=26, corner_radius=6,
            font=font(14), dropdown_font=font(13), fg_color=p.surface_alt, button_color=p.surface_alt,
            button_hover_color=p.border, text_color=p.text, dropdown_fg_color=p.surface_alt,
            dropdown_hover_color=p.border, dropdown_text_color=p.text, anchor="w",
        )
        self.adapter_menu.grid(row=1, column=0, sticky="w", padx=(18, 0), pady=(0, 11))
        ui.field_label(controls, "Subnet").grid(row=0, column=1, sticky="w", padx=(17, 0), pady=(11, 2))
        self.subnet_entry = ui.entry(controls, mono=True, width=176, height=26, corner_radius=6,
                                     placeholder_text="e.g. 10.0.0.0/22")
        self.subnet_entry.grid(row=1, column=1, sticky="w", padx=(17, 0), pady=(0, 11))
        self.subnet_entry.bind("<Return>", lambda e: self.start_scan())

        progress = ctk.CTkFrame(controls, fg_color="transparent")
        progress.grid(row=0, column=2, rowspan=2, sticky="new", padx=(18, 22), pady=(11, 0))
        self.status_var = ctk.StringVar(value="Ready to scan")
        ctk.CTkLabel(progress, textvariable=self.status_var, font=font(13), text_color=p.text_muted,
                     height=17, anchor="w").pack(fill="x")
        self.progress_bar = ctk.CTkProgressBar(progress, height=6, progress_color=p.success, fg_color=p.surface_alt)
        self.progress_bar.set(0)
        self.progress_bar.pack(fill="x", pady=(9, 0))

        self.scan_button = ui.primary_button(controls, "Scan", self.start_scan, icon_name="refresh",
                                             height=36, width=116, font=font(15, "bold"))
        self.scan_button.grid(row=0, column=3, rowspan=2, padx=(0, 16))

        # Stat cards
        stats = ctk.CTkFrame(page, fg_color="transparent")
        stats.pack(fill="x", pady=(15, 0))
        self.stat_labels = {}
        for col, (key, label, color) in enumerate((
            ("online", "devices online", p.text), ("web", "with a web page", p.secondary),
            ("new", "new since last scan", p.accent_text), ("gone", "gone since last scan", p.danger),
        )):
            stats.grid_columnconfigure(col, weight=1, uniform="stat")
            stat = ui.card(stats, height=58, corner_radius=12)
            stat.grid(row=0, column=col, sticky="ew", padx=(0 if col == 0 else 8, 0 if col == 3 else 8))
            stat.pack_propagate(False)
            number = ctk.CTkLabel(stat, text="0", font=font(31, "bold"), text_color=color, height=38)
            number.pack(side="left", padx=(18, 10))
            ctk.CTkLabel(stat, text=label, font=font(14), text_color=p.text_muted, height=20).pack(side="left", pady=(5, 0))
            self.stat_labels[key] = number

        # Filter + chips
        filters = ctk.CTkFrame(page, fg_color="transparent")
        filters.pack(fill="x", pady=(15, 0))
        search = ctk.CTkFrame(filters, fg_color=p.surface, corner_radius=10, border_width=1,
                              border_color=p.border, height=35, width=300)
        search.pack(side="left")
        search.pack_propagate(False)
        ui.icon_label(search, "search", p.text_muted, 16, p.surface).pack(side="left", padx=(13, 8))
        self.filter_entry = ctk.CTkEntry(search, font=font(14), border_width=0, fg_color=p.surface,
                                         text_color=p.text, height=28, placeholder_text="Filter this list...",
                                         placeholder_text_color=p.text_faint)
        self.filter_entry.pack(side="left", fill="x", expand=True, padx=(0, 10))
        self.filter_entry.bind("<KeyRelease>", lambda e: self.search_var.set(self.filter_entry.get()))
        self.chip_row = ctk.CTkFrame(filters, fg_color="transparent")
        self.chip_row.pack(side="left", padx=(14, 0))
        self.chip_buttons = {}

        # Table + detail panel
        body = ctk.CTkFrame(page, fg_color="transparent")
        body.pack(fill="both", expand=True, pady=(14, 0))
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(0, weight=1)
        table_card = ui.card(body, corner_radius=12)
        table_card.grid(row=0, column=0, sticky="nsew")
        self.table = DeviceTable(table_card, self)
        self.table.frame.pack(fill="both", expand=True, padx=2, pady=(4, 2))
        self.detail = ui.card(body, width=300, corner_radius=12)
        self.detail.grid(row=0, column=1, sticky="nsew", padx=(16, 0))
        self.detail.pack_propagate(False)
        self.detail.grid_propagate(False)

        self.refresh_adapters()
        self.refresh_view()
        self.root.after(100, self.poll_queue)

    # --- adapters ---

    def refresh_adapters(self):
        all_adapters = get_adapters()
        self.adapters = [a for a in all_adapters if not unscannable_reason(a)]
        self.adapter_labels = [adapter_label(a) for a in self.adapters]
        self.adapter_menu.configure(values=self.adapter_labels or ["No network found"])
        if self.adapter_labels:
            index = default_adapter_index(self.adapters)
            self.adapter_menu.set(self.adapter_labels[index])
            self.on_adapter_selected(self.adapter_labels[index])
        else:
            self.adapter_menu.set("No network found")
            self.status_var.set("No adapters with a network to scan - type a subnet instead.")

    def on_adapter_selected(self, label: str):
        if label not in self.adapter_labels:
            return
        adapter = self.adapters[self.adapter_labels.index(label)]
        self.gateway = adapter.get("gateway") or ""
        network = subnet_for_adapter(adapter)
        self.subnet_entry.delete(0, tk.END)
        self.subnet_entry.insert(0, str(network))
        if not self.scanning:
            self.load_previous(network)

    def load_previous(self, network):
        """Shows the last saved scan of this subnet until a new one runs."""
        record = last_scan(str(network))
        self.previous = record
        self.devices = {}
        self.selected_ip = None
        if record:
            for ip, device in record["devices"].items():
                self.devices[ip] = {
                    "mac": device.get("mac", ""), "hostname": device.get("hostname", ""),
                    "vendor": device.get("vendor", ""), "web": device.get("web", []),
                    "ports": device.get("ports", []), "title": device.get("title"),
                    "self": device.get("self", False),
                }
            self.result_note = (f"Last scan {ui.ago(record['time'])} · {record.get('hosts', 0)} hosts checked "
                                f"in {record.get('elapsed', 0):.1f} s")
            self.status_var.set(self.result_note)
            self.progress_bar.configure(progress_color=palette.success)
            self.progress_bar.set(1)
            self.scan_button.configure(text="Rescan")
        else:
            self.status_var.set("Ready to scan")
            self.progress_bar.set(0)
            self.scan_button.configure(text="Scan")
        self.refresh_view()

    # --- data shown ---

    def first_seen(self, mac):
        record = self.previous or {}
        return (record.get("first_seen") or {}).get(mac)

    def is_new(self, ip):
        record = self.previous
        if self.scanning:
            # Mid-scan: new means "not in the last saved scan".
            return bool(record) and self.devices[ip]["mac"] not in {d.get("mac") for d in record["devices"].values()}
        return bool(record) and ip in record.get("new", [])

    def gone_count(self):
        if self.scanning or not self.previous:
            return 0
        return len(self.previous.get("gone", []))

    def badges_for(self, ip):
        device = self.devices[ip]
        badges = []
        kind = device_type(ip, device, self.gateway)
        if kind in ("This PC", "Gateway"):
            badges.append((kind, "secondary"))
        if self.is_new(ip):
            badges.append(("New", "accent"))
        return badges

    def passes_filter(self, ip):
        device = self.devices[ip]
        chip = self.chip
        if chip == "web" and not device["web"]:
            return False
        if chip == "new" and not self.is_new(ip):
            return False
        if chip == "unknown" and device["vendor"]:
            return False
        if chip.startswith("vendor:") and vendor_group(device["vendor"]) != chip[7:]:
            return False
        term = self.search_var.get().strip().lower()
        if not term:
            return True
        haystack = " ".join(str(v) for v in (
            ip, device["mac"], device["mac"].replace(":", ""), device["hostname"], device["vendor"],
            device["title"] or "", device_type(ip, device, self.gateway),
        )).lower()
        return term in haystack

    def on_search_changed(self):
        text = self.search_var.get()
        if self.filter_entry.get() != text:
            self.filter_entry.delete(0, tk.END)
            if text:
                self.filter_entry.insert(0, text)
        self.schedule_refresh()

    def schedule_refresh(self):
        if not self.refresh_pending:
            self.refresh_pending = True
            self.root.after(120, self.refresh_view)

    def refresh_view(self):
        self.refresh_pending = False
        devices = self.devices
        ui.update(self.stat_labels["online"], text=str(len(devices)))
        ui.update(self.stat_labels["web"], text=str(sum(1 for d in devices.values() if d["web"])))
        ui.update(self.stat_labels["new"], text=str(sum(1 for ip in devices if self.is_new(ip))))
        ui.update(self.stat_labels["gone"], text=str(self.gone_count()))
        self.refresh_chips()

        key = SORT_KEYS[self.sort_column]
        rows = sorted((ip for ip in devices if self.passes_filter(ip)),
                      key=lambda ip: key(ip, devices[ip]), reverse=self.sort_reverse)
        self.table.set_rows(rows)
        ui.update(self.export_button, state="normal" if devices else "disabled")
        if self.selected_ip and self.selected_ip not in devices:
            self.selected_ip = None
        self.refresh_detail()

    def refresh_chips(self):
        devices = self.devices
        groups = {}
        for device in devices.values():
            group = vendor_group(device["vendor"])
            if group:
                groups[group] = groups.get(group, 0) + 1
        top_groups = sorted((g for g, n in groups.items() if n >= 2), key=lambda g: (-groups[g], g))[:3]
        chips = [("all", f"All {len(devices)}"),
                 ("web", f"Web pages {sum(1 for d in devices.values() if d['web'])}"),
                 ("new", f"New {sum(1 for ip in devices if self.is_new(ip))}")]
        chips += [(f"vendor:{g}", f"{g} {groups[g]}") for g in top_groups]
        unknown = sum(1 for d in devices.values() if not d["vendor"])
        if unknown and devices:
            chips.append(("unknown", f"Unknown {unknown}"))
        if self.chip not in [key for key, _ in chips]:
            self.chip = "all"

        p = palette
        keys = [key for key, _ in chips]
        if keys != list(self.chip_buttons):
            # A different set of chips - rebuild the row. (Counts changing,
            # or a different chip being picked, just updates them in place.)
            for child in self.chip_row.winfo_children():
                child.destroy()
            self.chip_buttons = {}
            for key, label in chips:
                button = ctk.CTkButton(self.chip_row, text=label, height=24, width=0, corner_radius=12,
                                       font=font(13, "bold"), command=lambda k=key: self.set_chip(k))
                button.pack(side="left", padx=(0, 8))
                self.chip_buttons[key] = button
        for key, label in chips:
            selected = key == self.chip
            ui.update(self.chip_buttons[key], text=label,
                      fg_color=p.accent if selected else p.surface_alt,
                      hover_color=p.accent_hover if selected else p.border,
                      text_color=p.on_accent if selected else p.text)

    def set_chip(self, key):
        self.chip = key
        self.refresh_view()

    def sort_by(self, column):
        if self.sort_column == column:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_column, self.sort_reverse = column, False
        self.refresh_view()

    # --- detail panel ---

    def select(self, ip):
        self.selected_ip = ip
        self.table.draw()
        self.refresh_detail()

    def refresh_detail(self):
        p = palette
        signature = (self.selected_ip, repr(self.devices.get(self.selected_ip)), self.is_new(self.selected_ip)
                     if self.selected_ip in self.devices else None)
        if getattr(self, "_detail_signature", None) == signature:
            return
        self._detail_signature = signature
        for child in self.detail.winfo_children():
            child.destroy()

        ip = self.selected_ip
        if ip is None or ip not in self.devices:
            empty = ctk.CTkFrame(self.detail, fg_color="transparent")
            empty.place(relx=0.5, rely=0.42, anchor="center")
            ui.IconChip(empty, "monitor", size=52, icon_size=28, tone="secondary", radius=12).pack()
            ctk.CTkLabel(empty, text="Select a device", font=font(16, "bold"), text_color=p.text,
                         height=22).pack(pady=(12, 2))
            ctk.CTkLabel(empty, text="Its details and next steps show up here.", font=font(13),
                         text_color=p.text_muted, height=18).pack()
            return

        device = self.devices[ip]
        inner = ctk.CTkFrame(self.detail, fg_color="transparent")
        inner.pack(fill="both", expand=True, padx=20, pady=(20, 18))

        top = ctk.CTkFrame(inner, fg_color="transparent")
        top.pack(fill="x")
        ui.IconChip(top, "monitor", size=52, icon_size=28, tone="secondary", radius=12).pack(side="left")
        names = ctk.CTkFrame(top, fg_color="transparent")
        names.pack(side="left", padx=(14, 0), fill="x", expand=True)
        title = device["hostname"] or device["vendor"] or ip
        scale = ui.scaling(self.detail)
        ctk.CTkLabel(names, text=self.table.fit(title, scale * 180, (FONT_FAMILY, -round(19 * scale), "bold")),
                     font=font(19, "bold"), text_color=p.text, height=25, anchor="w").pack(anchor="w")
        ctk.CTkLabel(names, text=self.table.fit(device["vendor"] or "Manufacturer unknown", scale * 180, (FONT_FAMILY, -round(14 * scale))),
                     font=font(14), text_color=p.text_muted, height=19, anchor="w").pack(anchor="w")

        kind = device_type(ip, device, self.gateway)
        tags = []
        if self.is_new(ip):
            tags.append((ui.spaced("New since last scan"), "accent"))
        if kind:
            tags.append((kind, "secondary"))
        if tags:
            # Flow the badges, starting a new line when the next won't fit.
            badge_font = _measure_font((FONT_FAMILY, -round(11 * scale), "bold"))
            room, used, tag_row = scale * 210, None, None
            for text, tone in tags:
                width = badge_font.measure(f"\u2002{text}\u2002") + scale * 10
                if used is None or used + width > room:
                    tag_row = ctk.CTkFrame(inner, fg_color="transparent")
                    tag_row.pack(fill="x", pady=(14 if used is None else 6, 0))
                    used = 0
                ui.badge(tag_row, text, tone, size=11).pack(side="left", padx=(0, 10))
                used += width

        facts = ctk.CTkFrame(inner, fg_color="transparent")
        facts.pack(fill="x", pady=(10, 0))
        seen = self.first_seen(device["mac"])
        rows = [("IP address", ip, True), ("MAC address", (device["mac"] or "—").upper(), bool(device["mac"])),
                ("First seen", self.format_seen(seen) if seen else ("This scan" if self.scanning else "—"), False),
                ("Open ports", ", ".join(str(port) for port in device["ports"]) or "none found", bool(device["ports"]))]
        for index, (label, value, copyable) in enumerate(rows):
            if index:
                ctk.CTkFrame(facts, fg_color=p.divider, height=1, corner_radius=0).pack(fill="x")
            row = ctk.CTkFrame(facts, fg_color="transparent", height=36)
            row.pack(fill="x")
            row.pack_propagate(False)
            ctk.CTkLabel(row, text=label, font=font(13), text_color=p.text_muted, height=18).pack(side="left")
            if copyable:
                copy = ui.icon_label(row, "copy", p.text_muted, 14, p.surface)
                copy.pack(side="right", padx=(8, 0))
                copy.configure(cursor="hand2")
                copy.bind("<Button-1>", lambda e, v=value, l=label: self.copy_to_clipboard(v, l))
            else:
                ctk.CTkFrame(row, fg_color="transparent", width=22, height=1).pack(side="right")
            ctk.CTkLabel(row, text=value, font=mono_font(13) if label != "First seen" else font(13),
                         text_color=p.text, height=18).pack(side="right")

        ctk.CTkLabel(inner, text=ui.spaced("Next steps"), font=font(11, "bold"), text_color=p.text_faint,
                     height=15, anchor="w").pack(anchor="w", pady=(16, 8))
        if kind == "Android TV":
            primary = ("Get Android TV public key", "key",
                       lambda: ui.open_tool("androidtv_pubkey", host=ip))
        elif device["web"]:
            primary = ("Open web page", "external", lambda: self.open_web_page(ip))
        else:
            primary = ("Watch IP", "eye", lambda: ui.open_tool("ip_monitor", ip=ip))
        ui.primary_button(inner, primary[0], primary[2], icon_name=primary[1], height=37,
                          font=font(14, "bold")).pack(fill="x")
        actions = ctk.CTkFrame(inner, fg_color="transparent")
        actions.pack(fill="x", pady=(9, 0))
        actions.grid_columnconfigure((0, 1), weight=1, uniform="action")
        if primary[1] == "eye":
            second = ("Copy IP", "copy", lambda: self.copy_to_clipboard(ip, "IP address"))
        else:
            second = ("Watch IP", "eye", lambda: ui.open_tool("ip_monitor", ip=ip))
        ui.secondary_button(actions, second[0], second[2], icon_name=second[1], height=37,
                            font=font(14, "bold")).grid(row=0, column=0, sticky="ew", padx=(0, 5))
        ui.secondary_button(actions, "Copy all", lambda: self.copy_all(ip), icon_name="copy", height=37,
                            font=font(14, "bold")).grid(row=0, column=1, sticky="ew", padx=(5, 0))

    @staticmethod
    def format_seen(timestamp):
        moment = time.localtime(timestamp)
        clock = time.strftime("%I:%M %p", moment).lstrip("0")
        today = time.localtime()
        if moment[:3] == today[:3]:
            return f"Today, {clock}"
        if time.localtime(time.time() - 86400)[:3] == moment[:3]:
            return f"Yesterday, {clock}"
        return time.strftime("%b %d, ", moment).replace(" 0", " ") + clock

    def copy_all(self, ip):
        device = self.devices[ip]
        lines = [
            f"Name: {device['hostname'] or '—'}",
            f"Manufacturer: {device['vendor'] or '—'}",
            f"IP address: {ip}",
            f"MAC address: {(device['mac'] or '—').upper()}",
            f"Open ports: {', '.join(str(p) for p in device['ports']) or 'none found'}",
        ]
        url = device_web_url(ip, device)
        if url:
            lines.append(f"Web page: {url}" + (f" ({device['title']})" if device["title"] and not device["title"].startswith("(") else ""))
        self.copy_to_clipboard("\n".join(lines), "device details")

    # --- actions ---

    def open_web_page(self, ip: str):
        device = self.devices.get(ip)
        url = device_web_url(ip, device)
        if url:
            webbrowser.open(url)
        else:
            self.status_var.set(f"No web page found on {ip}.")

    def copy_to_clipboard(self, value: str, label: str):
        ui.copy_to_clipboard(self.root, value)
        self.status_var.set(f"Copied {label}")

    def show_row_menu(self, ip, event):
        p = palette
        device = self.devices[ip]
        menu = tk.Menu(self.root, tearoff=0, bg=p.surface_alt, fg=p.text, activebackground=p.accent,
                       activeforeground=p.on_accent, bd=0, font=(FONT_FAMILY, 11))
        menu.add_command(label="Copy IP address", command=lambda: self.copy_to_clipboard(ip, "IP address"))
        menu.add_command(label="Copy MAC address", state="normal" if device["mac"] else "disabled",
                         command=lambda: self.copy_to_clipboard(device["mac"].upper(), "MAC address"))
        menu.add_command(label="Copy all details", command=lambda: self.copy_all(ip))
        menu.add_separator()
        menu.add_command(label="Open web page", state="normal" if device["web"] else "disabled",
                         command=lambda: self.open_web_page(ip))
        menu.add_command(label="Watch this IP", command=lambda: ui.open_tool("ip_monitor", ip=ip))
        menu.tk_popup(event.x_root, event.y_root)

    def export_csv(self):
        if not self.devices:
            return
        subnet = str(self.scan_network or self.subnet_entry.get().strip()).replace("/", "_")
        path = filedialog.asksaveasfilename(
            parent=self.root.winfo_toplevel(), title="Export devices", defaultextension=".csv",
            initialfile=f"devices_{subnet}.csv", filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
        )
        if not path:
            return
        key = SORT_KEYS["ip"]
        try:
            with open(path, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["IP address", "Hostname", "Manufacturer", "MAC address", "Type", "Web page",
                                 "Page title", "Open ports", "New since last scan", "First seen"])
                for ip in sorted(self.devices, key=lambda ip: key(ip, self.devices[ip])):
                    d = self.devices[ip]
                    seen = self.first_seen(d["mac"])
                    writer.writerow([
                        ip, d["hostname"], d["vendor"], d["mac"].upper(), device_type(ip, d, self.gateway),
                        device_web_url(ip, d) or "", d["title"] or "",
                        " ".join(str(p) for p in d["ports"]), "yes" if self.is_new(ip) else "",
                        time.strftime("%Y-%m-%d %H:%M", time.localtime(seen)) if seen else "",
                    ])
        except OSError as exc:
            messagebox.showerror("Export failed", str(exc))
            return
        self.status_var.set(f"Exported {len(self.devices)} devices to {os.path.basename(path)}")

    # --- launcher hooks ---

    def prefill(self, adapter_ip=None, scan=None, search=None, **_ignored):
        if adapter_ip and not self.scanning:
            for adapter, label in zip(self.adapters, self.adapter_labels):
                if adapter["ip"] == adapter_ip:
                    self.adapter_menu.set(label)
                    self.on_adapter_selected(label)
                    break
        if search is not None:
            self.search_var.set(search)
        if scan and not self.scanning:
            self.start_scan()

    def status_summary(self):
        if self.scanning:
            return ("active", f"Scanning {self.scan_network} · {int(self.progress * 100)}%")
        if self.devices:
            return ("done", f"Last: {len(self.devices)} devices")
        return ("idle", "Idle")

    # --- scanning ---

    def start_scan(self):
        if self.scanning:
            return
        cidr = self.subnet_entry.get().strip()
        try:
            network = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            messagebox.showerror("Invalid subnet", f"'{cidr}' is not a valid subnet, e.g. 192.168.1.0/24")
            return

        hosts = [str(ip) for ip in network.hosts()]
        if len(hosts) > MAX_HOSTS:
            link_local_note = (
                "\n\n169.254.x.x is a self-assigned range: it usually means an adapter isn't "
                "connected to a real network (Tailscale uses one while it's disconnected)."
                if network.is_link_local else ""
            )
            messagebox.showerror(
                "Subnet too large",
                f"{cidr} has {len(hosts)} addresses to ping, which would take a while. "
                f"Any CIDR size works here (/16, /22, /28, ...) as long as it's {MAX_HOSTS} "
                "hosts or fewer - e.g. a /22 or smaller, or split a larger range into a few "
                "smaller scans." + link_local_note,
            )
            return

        # This PC never shows up in its own ARP table, so add it directly.
        own = next((a for a in self.adapters if ipaddress.ip_address(a["ip"]) in network), None)
        self.previous = last_scan(str(network))
        self.scanning = True
        self.scan_network = network
        self.scan_started = time.time()
        self.progress = 0.0
        self.devices = {}
        self.selected_ip = None
        self.scan_button.configure(state="disabled", text="Scanning…")
        self.progress_bar.configure(progress_color=palette.accent)
        self.progress_bar.set(0)
        self.status_var.set(f"Scanning {network} ({len(hosts)} hosts)...")
        ui.record_activity(f"scan:{network}", "search", f"Scanning {network}", f"{len(hosts)} hosts", running=True)
        self.refresh_view()

        threading.Thread(target=self.scan_worker, args=(hosts, network, own), daemon=True).start()

    def scan_worker(self, hosts: list, network: ipaddress.IPv4Network, own):
        sweep_subnet(hosts, self.gui_queue)
        arp = get_arp_table()
        if own and own.get("mac"):
            arp[own["ip"]] = own["mac"]

        host_set = set(hosts)
        found = [(ipaddress.ip_address(ip), ip, mac) for ip, mac in arp.items() if ip in host_set]
        found.sort(key=lambda d: d[0])

        ips = [ip for _, ip, _ in found]
        ip_by_mac = {mac: ip for _, ip, mac in found}
        self.gui_queue.put(("devices", [(ip, mac, own is not None and ip == own["ip"]) for _, ip, mac in found]))

        # Hostname, manufacturer, and port checks are independent I/O, so
        # they run at the same time instead of one after another.
        workers = [
            threading.Thread(target=resolve_hostnames, args=(ips, self.gui_queue), daemon=True),
            threading.Thread(target=resolve_vendors, args=(ip_by_mac, self.gui_queue), daemon=True),
            threading.Thread(target=resolve_web_servers, args=(ips, self.gui_queue), daemon=True),
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()

        self.gui_queue.put(("scan_complete", (len(hosts), network)))

    def finish_scan(self, host_count, network):
        elapsed = time.time() - self.scan_started
        now = time.time()
        history = load_history()
        previous = history.get(str(network)) or {}
        before = {d.get("mac"): (ip, d) for ip, d in (previous.get("devices") or {}).items() if d.get("mac")}
        current_macs = {d["mac"] for d in self.devices.values() if d["mac"]}
        first_seen = dict(previous.get("first_seen") or {})
        for mac in current_macs:
            first_seen.setdefault(mac, now)
        new = [ip for ip, d in self.devices.items() if previous and d["mac"] not in before]
        gone = [{"ip": ip, "mac": mac, "hostname": d.get("hostname", ""), "vendor": d.get("vendor", "")}
                for mac, (ip, d) in before.items() if mac not in current_macs]
        record = {
            "time": now, "elapsed": round(elapsed, 1), "hosts": host_count,
            "devices": {ip: dict(d) for ip, d in self.devices.items()},
            "new": new, "gone": gone, "first_seen": first_seen,
        }
        history[str(network)] = record
        save_history(history)

        self.previous = record
        self.scanning = False
        self.progress = 1.0
        self.result_note = f"Scan complete · {host_count} hosts checked in {elapsed:.1f} s"
        self.status_var.set(self.result_note)
        self.progress_bar.configure(progress_color=palette.success)
        self.progress_bar.set(1)
        self.scan_button.configure(state="normal", text="Rescan")
        detail = f"{len(self.devices)} devices" + (f" · {len(new)} new" if new else "")
        ui.finish_activity(f"scan:{network}", detail=detail, title=f"Scanned {network}")
        self.refresh_view()

    def poll_queue(self):
        changed = False
        try:
            while True:
                kind, payload = self.gui_queue.get_nowait()
                changed = True
                if kind == "progress":
                    label, completed, total = payload
                    self.status_var.set(f"{label}... {completed}/{total}")
                    self.progress = completed / total if total else 0
                    self.progress_bar.set(self.progress)
                elif kind == "status":
                    self.status_var.set(payload)
                elif kind == "devices":
                    for ip, mac, is_self in payload:
                        self.devices[ip] = {"mac": mac, "hostname": "", "vendor": "", "web": [], "ports": [],
                                            "title": None, "url": None, "self": is_self}
                elif kind == "field":
                    ip, field, value = payload
                    if ip in self.devices:
                        self.devices[ip][field] = value
                elif kind == "scan_complete":
                    self.finish_scan(*payload)
        except queue.Empty:
            pass
        if changed:
            self.schedule_refresh()
        self.root.after(100, self.poll_queue)


if __name__ == "__main__":
    ui.run_standalone(NetworkScannerApp)
