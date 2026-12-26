"""Impersonates the DoH servers of the control program's providers.

Listens on port 443 of every address of every configured DoH server (the test binds them
to the loopback device of its network namespace) and answers DNS over HTTPS (RFC 8484)
over HTTP/2, with certificates the test's CA issued for the providers' real names.

What it answers and how each server behaves is read from the state file on every
connection and query, so the test can change it between runs:

  {"answers": {"name": {"A": [...], "AAAA": [...]}},   names missing: NXDOMAIN
   "modes": {"doh host": "mode"}}                       default "good"

Modes: good, expired (an expired certificate), untrusted (a certificate of another CA),
tls12 (TLS 1.2 at most), http1 (HTTP/1.1 only), refuse-second (refuses the second stream of
a connection, as some real servers do), hang (accepts TCP and then says nothing).

Every connection, handshake and query is appended to the log as a JSON line.

Usage: doh_server.py CONFIG.json   (needs the h2 package)
"""

import json
import pathlib
import socket
import ssl
import struct
import sys
import threading
import time

import h2.config
import h2.connection
import h2.errors
import h2.events

CONFIG = json.loads(pathlib.Path(sys.argv[1]).read_text())
STATE = pathlib.Path(CONFIG["state"])
LOG = pathlib.Path(CONFIG["log"])
LOG_LOCK = threading.Lock()


def state():
    return json.loads(STATE.read_text())


def log(**event):
    with LOG_LOCK, LOG.open("a") as f:
        f.write(json.dumps({"time": time.time(), **event}) + "\n")


def context(chain, key, maximum=None, alpn=("h2", "http/1.1")):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(chain, key)
    ctx.set_alpn_protocols(list(alpn))
    if maximum:
        ctx.maximum_version = maximum
    return ctx


CERTS = CONFIG["certs"]
CONTEXTS = {
    "good": context(*CERTS["good"]),
    "refuse-second": context(*CERTS["good"]),
    "expired": context(*CERTS["expired"]),
    "untrusted": context(*CERTS["untrusted"]),
    "tls12": context(*CERTS["good"], maximum=ssl.TLSVersion.TLSv1_2),
    "http1": context(*CERTS["good"], alpn=("http/1.1",)),
}


# --- DNS ----------------------------------------------------------------------

def question(query):
    labels, offset = [], 12
    while query[offset]:
        length = query[offset]
        labels.append(query[offset + 1:offset + 1 + length].decode())
        offset += 1 + length
    qtype = struct.unpack(">H", query[offset + 1:offset + 3])[0]
    return ".".join(labels).lower(), qtype, offset + 5


def answer(query):
    name, qtype, end = question(query)
    kind = {1: "A", 28: "AAAA"}.get(qtype)
    records = state()["answers"].get(name)
    header = query[:2]
    if records is None:
        return name, kind, header + struct.pack(">HHHHH", 0x8183, 1, 0, 0, 0) + query[12:end]
    addresses = records.get(kind, [])
    family = socket.AF_INET if kind == "A" else socket.AF_INET6
    rrs = b"".join(
        struct.pack(">HHHIH", 0xC00C, qtype, 1, 60, 4 if kind == "A" else 16) + socket.inet_pton(family, a)
        for a in addresses)
    return name, kind, header + struct.pack(">HHHHH", 0x8180, 1, len(addresses), 0, 0) + query[12:end] + rrs


# --- HTTP/2 -------------------------------------------------------------------

def serve_h2(tls, provider, family, mode):
    connection = h2.connection.H2Connection(h2.config.H2Configuration(client_side=False, header_encoding="utf-8"))
    connection.initiate_connection()
    tls.sendall(connection.data_to_send())
    streams = {}
    while data := tls.recv(65535):
        for event in connection.receive_data(data):
            if isinstance(event, h2.events.RequestReceived):
                if mode == "refuse-second" and event.stream_id == 3:
                    connection.reset_stream(event.stream_id, h2.errors.ErrorCodes.REFUSED_STREAM)
                    log(provider=provider, family=family, event="refused", stream=event.stream_id)
                    continue
                streams[event.stream_id] = {"headers": dict(event.headers), "body": b""}
            elif isinstance(event, h2.events.DataReceived) and event.stream_id in streams:
                streams[event.stream_id]["body"] += event.data
                connection.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
            elif isinstance(event, h2.events.StreamEnded) and event.stream_id in streams:
                request = streams.pop(event.stream_id)
                name, kind, body = answer(request["body"])
                log(provider=provider, family=family, event="query", name=name, type=kind,
                    method=request["headers"].get(":method"), path=request["headers"].get(":path"),
                    content_type=request["headers"].get("content-type"))
                connection.send_headers(event.stream_id, [
                    (":status", "200"), ("content-type", "application/dns-message"),
                    ("content-length", str(len(body)))])
                connection.send_data(event.stream_id, body, end_stream=True)
            elif isinstance(event, h2.events.ConnectionTerminated):
                return
        tls.sendall(connection.data_to_send())


def handle(conn, provider, family):
    with conn:
        mode = state()["modes"].get(provider, "good")
        log(provider=provider, family=family, event="connect", mode=mode)
        if mode == "hang":
            time.sleep(600)
            return
        conn.settimeout(120)
        try:
            tls = CONTEXTS[mode].wrap_socket(conn, server_side=True)
        except (ssl.SSLError, OSError) as e:
            log(provider=provider, family=family, event="handshake failed", error=str(e))
            return
        log(provider=provider, family=family, event="tls", version=tls.version(),
            alpn=tls.selected_alpn_protocol(), group=getattr(tls, "group", lambda: None)())
        try:
            if tls.selected_alpn_protocol() == "h2":
                serve_h2(tls, provider, family, mode)
            else:
                tls.recv(1)
        except (ssl.SSLError, OSError) as e:
            log(provider=provider, family=family, event="closed", error=str(e))


def listen(address, provider):
    family = "ipv6" if ":" in address else "ipv4"
    server = socket.socket(socket.AF_INET6 if family == "ipv6" else socket.AF_INET)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((address, 443))
    server.listen(64)

    def accept():
        while True:
            conn, _ = server.accept()
            threading.Thread(target=handle, args=(conn, provider, family), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()


for server in CONFIG["providers"]:
    for address in server["addresses"]:
        listen(address, server["host"])
pathlib.Path(CONFIG["ready"]).touch()
threading.Event().wait()
