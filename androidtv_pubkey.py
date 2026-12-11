"""
Android TV Public Key Extractor
---------------------------------
Connects to an Android TV / Google Cast remote-pairing service over TLS and
pulls out its RSA public key (modulus + exponent), formatted for pasting
straight into a driver's "Device Public Key Modulus"/"Exponent" properties.

How it works:
- Opens a raw TLS connection to the given host:port (default 6467, the
  standard Android TV remote-pairing port) without verifying the
  certificate - same as `openssl s_client`, since the device's cert is
  normally self-signed and we just want to read the public key it presents,
  not validate a trust chain.
- Reads the certificate's DER bytes directly off the socket via Python's
  built-in ssl module (no external `openssl` binary needed - handy since
  Windows doesn't ship one).
- Locates the RSA public key inside the certificate by finding the
  rsaEncryption OID (1.2.840.113549.1.1.1) and decoding the ASN.1/DER
  SubjectPublicKeyInfo that follows it - a small hand-rolled parser, since
  doing this "properly" would need the third-party `cryptography` package,
  which isn't part of the Python standard library.
- Formats the modulus as continuous uppercase hex with no separators (the
  same format `openssl x509 -noout -modulus` prints after its "Modulus="
  prefix is stripped), and the exponent as plain decimal - verified to
  match openssl's output byte-for-byte against a locally generated test
  certificate.

Uses the vendored customtkinter package in vendor/ for its UI, plus the
rest of the Python standard library (no scapy/openssl/cryptography needed).
"""

import queue
import socket
import ssl
import threading
import time

import pandora_ui as ui
from pandora_theme import ctk, palette, font, mono_font

DEFAULT_PORT = 6467
CONNECT_TIMEOUT = 5.0

RSA_ENCRYPTION_OID = bytes.fromhex("06092a864886f70d010101")  # 1.2.840.113549.1.1.1


def read_der_length(data: bytes, offset: int):
    first = data[offset]
    if first < 0x80:
        return first, offset + 1
    num_bytes = first & 0x7F
    length = int.from_bytes(data[offset + 1:offset + 1 + num_bytes], "big")
    return length, offset + 1 + num_bytes


def extract_rsa_modulus_exponent(der_cert: bytes):
    idx = der_cert.find(RSA_ENCRYPTION_OID)
    if idx == -1:
        raise ValueError("This certificate's public key isn't RSA (no rsaEncryption OID found).")

    pos = idx + len(RSA_ENCRYPTION_OID)
    if der_cert[pos:pos + 2] == b"\x05\x00":  # AlgorithmIdentifier's trailing NULL param
        pos += 2

    if der_cert[pos] != 0x03:  # BIT STRING
        raise ValueError("Unexpected certificate structure (no BIT STRING after RSA algorithm ID).")
    pos += 1
    bitstr_len, pos = read_der_length(der_cert, pos)
    pos += 1  # skip the "unused bits" byte (0 for a byte-aligned key)
    rsa_seq = der_cert[pos:pos + bitstr_len - 1]

    if rsa_seq[0] != 0x30:  # SEQUENCE
        raise ValueError("Unexpected certificate structure (no RSAPublicKey SEQUENCE).")
    _seq_len, p = read_der_length(rsa_seq, 1)

    if rsa_seq[p] != 0x02:  # INTEGER (modulus)
        raise ValueError("Unexpected certificate structure (no modulus INTEGER).")
    mod_len, p2 = read_der_length(rsa_seq, p + 1)
    modulus_bytes = rsa_seq[p2:p2 + mod_len]
    p3 = p2 + mod_len

    if rsa_seq[p3] != 0x02:  # INTEGER (exponent)
        raise ValueError("Unexpected certificate structure (no exponent INTEGER).")
    exp_len, p4 = read_der_length(rsa_seq, p3 + 1)
    exponent_bytes = rsa_seq[p4:p4 + exp_len]

    # DER left-pads an INTEGER with one 0x00 byte when the true high bit
    # would otherwise look like a sign bit - that byte isn't part of the
    # modulus's value, so openssl's -modulus output strips it; match that.
    if len(modulus_bytes) > 1 and modulus_bytes[0] == 0x00:
        modulus_bytes = modulus_bytes[1:]
    modulus_hex = modulus_bytes.hex().upper()

    exponent_int = int.from_bytes(exponent_bytes, "big")
    return modulus_hex, exponent_int


def fetch_der_certificate(host: str, port: int, timeout: float = CONNECT_TIMEOUT) -> bytes:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with context.wrap_socket(sock, server_hostname=host) as tls_sock:
            return tls_sock.getpeercert(binary_form=True)


class AndroidTvPubkeyApp:
    def __init__(self, root: ctk.CTk):
        self.root = root
        root.title("Android TV Key")
        root.geometry("1100x700")
        root.configure(fg_color=palette.bg)
        p = palette

        self.gui_queue = queue.Queue()
        self.fetching = None   # (host, port) while connecting
        self.result = None     # dict once a key has been read

        page = ctk.CTkFrame(root, fg_color="transparent")
        page.pack(fill="both", expand=True, padx=32, pady=(24, 16))
        header, _actions = ui.page_header(page, "key", "Android TV Key",
                                          "Pull a device's RSA public key from its TLS cert, ready for driver pairing.")
        header.pack(fill="x")

        controls = ui.card(page)
        controls.pack(fill="x", pady=(20, 0))
        ui.field_label(controls, "Device IP").grid(row=0, column=0, sticky="w", padx=(18, 0), pady=(11, 2))
        self.host_entry = ui.entry(controls, mono=True, width=220, height=30, corner_radius=6,
                                   placeholder_text="e.g. 192.168.1.57")
        self.host_entry.grid(row=1, column=0, sticky="w", padx=(18, 0), pady=(0, 13))
        ui.field_label(controls, "Port").grid(row=0, column=1, sticky="w", padx=(14, 0), pady=(11, 2))
        self.port_entry = ui.entry(controls, mono=True, width=84, height=30, corner_radius=6)
        self.port_entry.grid(row=1, column=1, sticky="w", padx=(14, 0), pady=(0, 13))
        self.port_entry.insert(0, str(DEFAULT_PORT))
        self.fetch_button = ui.primary_button(controls, "Fetch public key", self.start_fetch, icon_name="key", width=170)
        self.fetch_button.grid(row=0, column=2, rowspan=2, sticky="s", padx=(16, 0), pady=(11, 13))
        for widget in (self.host_entry, self.port_entry):
            widget.bind("<Return>", lambda e: self.start_fetch())
        controls.grid_columnconfigure(3, weight=1)
        self.status_var = ctk.StringVar(value="Reads the certificate on the pairing port - no openssl needed")
        ctk.CTkLabel(controls, textvariable=self.status_var, font=font(13), text_color=p.text_muted, height=18,
                     anchor="e", justify="right", wraplength=360).grid(row=0, column=3, rowspan=2, sticky="e", padx=(16, 22))

        self.result_card = ui.card(page, corner_radius=12)
        self.result_card.pack(fill="both", expand=True, pady=(15, 0))
        self.show_result()

        self.root.after(100, self.poll_queue)

    # --- result panel ---

    def show_result(self):
        p = palette
        for child in self.result_card.winfo_children():
            child.destroy()
        if not self.result:
            empty = ctk.CTkFrame(self.result_card, fg_color="transparent")
            empty.place(relx=0.5, rely=0.42, anchor="center")
            ui.IconChip(empty, "key", size=52, icon_size=28, tone="secondary", radius=12).pack()
            busy = self.fetching is not None
            ctk.CTkLabel(empty, text="Reading the certificate…" if busy else "No key yet", font=font(16, "bold"),
                         text_color=p.text, height=22).pack(pady=(12, 2))
            ctk.CTkLabel(empty, text="Enter the TV's IP address and fetch its key.\n"
                                    "The TV needs to be on the same network.",
                         font=font(13), text_color=p.text_muted, height=36, justify="center").pack()
            return

        r = self.result
        inner = ctk.CTkFrame(self.result_card, fg_color="transparent")
        inner.pack(fill="both", expand=True, padx=22, pady=(20, 20))
        top = ctk.CTkFrame(inner, fg_color="transparent")
        top.pack(fill="x")
        ui.IconChip(top, "check", size=52, icon_size=28, tone="secondary", radius=12).pack(side="left")
        names = ctk.CTkFrame(top, fg_color="transparent")
        names.pack(side="left", padx=(14, 0))
        ctk.CTkLabel(names, text=f"{r['bits']}-bit RSA public key", font=font(19, "bold"), text_color=p.text,
                     height=25, anchor="w").pack(anchor="w")
        ctk.CTkLabel(names, text=f"from {r['host']}:{r['port']} · read {time.strftime('%I:%M %p', time.localtime(r['time'])).lstrip('0')}",
                     font=font(14), text_color=p.text_muted, height=19, anchor="w").pack(anchor="w")
        ui.primary_button(top, "Copy both", self.copy_both, icon_name="copy", height=37, width=130).pack(side="right")

        modulus_head = ctk.CTkFrame(inner, fg_color="transparent")
        modulus_head.pack(fill="x", pady=(20, 6))
        ctk.CTkLabel(modulus_head, text=ui.spaced("Modulus"), font=font(11, "bold"), text_color=p.text_faint,
                     height=15).pack(side="left")
        ctk.CTkLabel(modulus_head, text=f"{len(r['modulus'])} hex digits", font=font(12), text_color=p.text_faint,
                     height=15).pack(side="left", padx=(10, 0))
        ui.secondary_button(modulus_head, "Copy", lambda: self.copy(r["modulus"], "modulus"), icon_name="copy",
                            height=28, width=80, font=font(13, "bold")).pack(side="right")
        box = ctk.CTkTextbox(inner, font=mono_font(13), fg_color=p.surface_alt, text_color=p.text, border_width=0,
                             corner_radius=8, wrap="char", height=120)
        box.pack(fill="both", expand=True)
        box.insert("1.0", r["modulus"])
        box.configure(state="disabled")

        exponent_row = ctk.CTkFrame(inner, fg_color="transparent")
        exponent_row.pack(fill="x", pady=(16, 0))
        ctk.CTkLabel(exponent_row, text=ui.spaced("Exponent"), font=font(11, "bold"), text_color=p.text_faint,
                     height=15).pack(side="left")
        ctk.CTkLabel(exponent_row, text=str(r["exponent"]), font=mono_font(15, "bold"), text_color=p.text,
                     height=20).pack(side="left", padx=(16, 0))
        ui.secondary_button(exponent_row, "Copy", lambda: self.copy(str(r["exponent"]), "exponent"), icon_name="copy",
                            height=28, width=80, font=font(13, "bold")).pack(side="right")

    # --- fetching ---

    def start_fetch(self):
        if self.fetching:
            return
        host = self.host_entry.get().strip()
        port_text = self.port_entry.get().strip()
        if not host:
            self.status_var.set("Enter the device's IP address first.")
            return
        try:
            port = int(port_text)
        except ValueError:
            self.status_var.set(f"'{port_text}' isn't a valid port number.")
            return

        self.fetching = (host, port)
        self.result = None
        self.fetch_button.configure(state="disabled")
        self.status_var.set(f"Connecting to {host}:{port}...")
        self.show_result()
        threading.Thread(target=self.fetch_worker, args=(host, port), daemon=True).start()

    def fetch_worker(self, host: str, port: int):
        try:
            der_cert = fetch_der_certificate(host, port)
            modulus_hex, exponent_int = extract_rsa_modulus_exponent(der_cert)
            self.gui_queue.put(("ok", (modulus_hex, exponent_int, host, port)))
        except (OSError, ssl.SSLError, ValueError) as exc:
            self.gui_queue.put(("error", str(exc)))

    def poll_queue(self):
        try:
            while True:
                kind, payload = self.gui_queue.get_nowait()
                if kind == "ok":
                    modulus_hex, exponent_int, host, port = payload
                    bits = int(modulus_hex, 16).bit_length()
                    self.result = {"modulus": modulus_hex, "exponent": exponent_int, "host": host, "port": port,
                                   "bits": bits, "time": time.time()}
                    self.status_var.set(f"Read the public key from {host}:{port}.")
                    ui.record_activity(f"pubkey:{host}", "key", f"Read public key from {host}", f"{bits}-bit RSA key")
                elif kind == "error":
                    self.status_var.set(f"Couldn't read a key: {payload}")
                self.fetching = None
                self.fetch_button.configure(state="normal")
                self.show_result()
        except queue.Empty:
            pass
        self.root.after(100, self.poll_queue)

    def copy(self, value: str, label: str):
        ui.copy_to_clipboard(self.root, value)
        self.status_var.set(f"Copied the {label} to the clipboard.")
        if self.result:
            ui.record_activity(f"pubkey:{self.result['host']}", "key", f"Read public key from {self.result['host']}",
                               f"{self.result['bits']}-bit RSA key · copied to clipboard")

    def copy_both(self):
        r = self.result
        self.copy(f"Modulus: {r['modulus']}\nExponent: {r['exponent']}", "modulus and exponent")

    # --- launcher hooks ---

    def prefill(self, host=None, port=None, fetch=None, **_ignored):
        if host:
            self.host_entry.delete(0, "end")
            self.host_entry.insert(0, host)
        if port:
            self.port_entry.delete(0, "end")
            self.port_entry.insert(0, str(port))
        if fetch:
            self.start_fetch()

    def status_summary(self):
        if self.fetching:
            return ("active", f"Connecting to {self.fetching[0]}")
        if self.result:
            return ("done", f"Key from {self.result['host']}")
        return ("idle", "Idle")


if __name__ == "__main__":
    ui.run_standalone(AndroidTvPubkeyApp)
