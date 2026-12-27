"""Impersonates the repository host of the control program's upgrade (github.com) and the
host its release files are redirected to.

Listens on port 443 of the given addresses and answers over HTTP/2, with a certificate the
test's CA issued for both names, by the request's host:

  POST https://HOST/REPOSITORY.git/git-upload-pack    git's protocol v2 ls-refs: the refs of
       the state whose names start with a requested ref-prefix
  GET  https://HOST/REPOSITORY/releases/download/TAG/FILE    a 302 to the file host if the
       state has the release, 404 if not
  GET  https://FILES/TAG/FILE?token=...    the release's file

What it answers is read from the state file on every request, so the test can change it
between runs:

  {"github": {"refs": {"refs/heads/main": "<object id>"},
              "releases": {"<tag>": "/path/of/the/file"},
              "mode": "good"}}

Modes: good, expired (an expired certificate), hang-refs (ls-refs requests get no answer),
oversize (the file is 9 MiB of zeros, with its content-length), oversize-unannounced (the
same without a content-length), truncated (the file stops halfway, the stream reset).

Every connection, handshake and request is appended to the log as a JSON line.

Usage: github_server.py CONFIG.json   (needs the h2 package)
  CONFIG: {"host", "files", "repository", "addresses", "state", "log", "ready",
           "certs": {"good": [pem, key], "expired": [pem, key]}}
"""

import json
import pathlib
import socket
import ssl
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
HOST, FILES, REPOSITORY = CONFIG["host"], CONFIG["files"], CONFIG["repository"]
OVERSIZE = 9 * 1024 * 1024
LOGGED_HEADERS = ["git-protocol", "content-type", "accept", "user-agent"]


def state():
    return json.loads(STATE.read_text()).get("github", {})


def log(**event):
    with LOG_LOCK, LOG.open("a") as f:
        f.write(json.dumps({"time": time.time(), **event}) + "\n")


def context(chain, key):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(chain, key)
    ctx.set_alpn_protocols(["h2"])
    return ctx


CONTEXTS = {mode: context(*CONFIG["certs"][mode]) for mode in ["good", "expired"]}


# --- git ----------------------------------------------------------------------

def pkt_lines(data):
    """The packets of a pkt-line stream: payloads (bytes), or "flush", "delim", "end"."""
    packets, rest = [], data
    while len(rest) >= 4:
        length = int(rest[:4], 16)
        if length < 4:
            packets.append(["flush", "delim", "end", "?"][length])
            rest = rest[4:]
        else:
            packets.append(rest[4:length])
            rest = rest[length:]
    return packets


def pkt_line(text):
    payload = text.encode()
    return b"%04x" % (len(payload) + 4) + payload


def ls_refs(body, refs):
    """The command and arguments of an ls-refs request, and the reply."""
    packets = pkt_lines(body)
    text = [p.decode().rstrip("\n") for p in packets if isinstance(p, bytes)]
    command = text[0] if text else ""
    prefixes = [t.removeprefix("ref-prefix ") for t in text[1:] if t.startswith("ref-prefix ")]
    lines = [f"{oid} {name}\n" for name, oid in sorted(refs.items())
             if any(name.startswith(p) for p in prefixes)]
    return command, text[1:], b"".join(pkt_line(line) for line in lines) + b"0000"


# --- HTTP/2 -------------------------------------------------------------------

class Stream:
    """One HTTP/2 connection's sending side, with flow control."""

    def __init__(self, tls, connection):
        self.tls, self.connection = tls, connection

    def flush(self):
        self.tls.sendall(self.connection.data_to_send())

    def headers(self, stream_id, status, headers=(), end=False):
        self.connection.send_headers(stream_id, [(":status", str(status)), *headers], end_stream=end)
        self.flush()

    def body(self, stream_id, data, end=True):
        """Send `data`, waiting for the client's window updates; False if the client reset the
        stream."""
        offset = 0
        while offset < len(data):
            size = min(self.connection.local_flow_control_window(stream_id),
                       self.connection.max_outbound_frame_size, len(data) - offset)
            if size <= 0:
                incoming = self.tls.recv(65535)
                if not incoming:
                    return False
                for event in self.connection.receive_data(incoming):
                    if isinstance(event, h2.events.StreamReset) and event.stream_id == stream_id:
                        log(event="reset by the client", stream=stream_id, sent=offset)
                        return False
                    if isinstance(event, h2.events.ConnectionTerminated):
                        return False
                self.flush()
                continue
            self.connection.send_data(stream_id, data[offset:offset + size])
            offset += size
            self.flush()
        if end:
            self.connection.end_stream(stream_id)
            self.flush()
        return True


def respond(stream, stream_id, request, family):
    """Answer one request; returns what the log records about the answer."""
    headers = request["headers"]
    host = headers.get(":authority", "").split(":")[0]
    method, path = headers.get(":method"), headers.get(":path", "")
    github = state()
    mode = github.get("mode", "good")
    log(event="request", family=family, host=host, method=method, path=path,
        headers={h: headers[h] for h in LOGGED_HEADERS if h in headers},
        body=request["body"].decode(errors="replace"))
    prefix = f"/{REPOSITORY}/releases/download/"

    if host == HOST and method == "POST" and path == f"/{REPOSITORY}.git/git-upload-pack":
        command, arguments, reply = ls_refs(request["body"], github.get("refs", {}))
        log(event="ls-refs", command=command, arguments=arguments)
        if mode == "hang-refs":
            return "no answer"
        stream.headers(stream_id, 200, [("content-type", "application/x-git-upload-pack-result"),
                                        ("content-length", str(len(reply)))])
        stream.body(stream_id, reply)
        return 200

    if host == HOST and method == "GET" and path.startswith(prefix):
        tag, _, file = path[len(prefix):].partition("/")
        if tag in github.get("releases", {}) and "/" not in file:
            location = f"https://{FILES}/{tag}/{file}?token=signed-and-secret"
            stream.headers(stream_id, 302, [("location", location), ("content-length", "0")], end=True)
            return 302

    if host == FILES and method == "GET":
        tag, _, rest = path.lstrip("/").partition("/")
        source = github.get("releases", {}).get(tag)
        if source:
            data = pathlib.Path(source).read_bytes()
            announced = [("content-length", str(len(data)))]
            if mode in ("oversize", "oversize-unannounced"):
                data = bytes(OVERSIZE)
                announced = [("content-length", str(len(data)))] if mode == "oversize" else []
            stream.headers(stream_id, 200, [("content-type", "application/octet-stream"), *announced])
            if mode == "truncated":
                stream.body(stream_id, data[:len(data) // 2], end=False)
                stream.connection.reset_stream(stream_id, h2.errors.ErrorCodes.INTERNAL_ERROR)
                stream.flush()
                return "truncated"
            complete = stream.body(stream_id, data)
            return 200 if complete else "reset"

    body = b"Not Found"
    stream.headers(stream_id, 404, [("content-type", "text/plain"), ("content-length", str(len(body)))])
    stream.body(stream_id, body)
    return 404


def serve_h2(tls, family):
    connection = h2.connection.H2Connection(h2.config.H2Configuration(client_side=False, header_encoding="utf-8"))
    connection.initiate_connection()
    stream = Stream(tls, connection)
    stream.flush()
    requests = {}
    while data := tls.recv(65535):
        for event in connection.receive_data(data):
            if isinstance(event, h2.events.RequestReceived):
                requests[event.stream_id] = {"headers": dict(event.headers), "body": b""}
                if event.stream_ended:
                    log(event="answered", stream=event.stream_id,
                        status=respond(stream, event.stream_id, requests.pop(event.stream_id), family))
            elif isinstance(event, h2.events.DataReceived) and event.stream_id in requests:
                requests[event.stream_id]["body"] += event.data
                connection.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
            elif isinstance(event, h2.events.StreamEnded) and event.stream_id in requests:
                log(event="answered", stream=event.stream_id,
                    status=respond(stream, event.stream_id, requests.pop(event.stream_id), family))
            elif isinstance(event, h2.events.ConnectionTerminated):
                return
        stream.flush()


def handle(conn, family):
    with conn:
        mode = state().get("mode", "good")
        log(event="connect", family=family, mode=mode)
        conn.settimeout(120)
        try:
            tls = CONTEXTS["expired" if mode == "expired" else "good"].wrap_socket(conn, server_side=True)
        except (ssl.SSLError, OSError) as e:
            log(event="handshake failed", family=family, error=str(e))
            return
        log(event="tls", family=family, version=tls.version(), alpn=tls.selected_alpn_protocol())
        try:
            serve_h2(tls, family)
        except (ssl.SSLError, OSError) as e:
            log(event="closed", family=family, error=str(e))


def listen(address):
    family = "ipv6" if ":" in address else "ipv4"
    server = socket.socket(socket.AF_INET6 if family == "ipv6" else socket.AF_INET)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((address, 443))
    server.listen(64)

    def accept():
        while True:
            conn, _ = server.accept()
            threading.Thread(target=handle, args=(conn, family), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()


for address in CONFIG["addresses"]:
    listen(address)
pathlib.Path(CONFIG["ready"]).touch()
threading.Event().wait()
