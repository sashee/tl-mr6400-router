"""The laptop side of mcp-register, for the VM tests: the MCP server an agent
runs (host-tools-mcp, spoken to over stdio like an agent does), the broker
that mcp-register connects to, and ssh-mcp, which forwards the broker's
socket to the remote machine.

All three find each other through $TMPDIR/host-tools-mcp, so each test gets
its own TMPDIR.
"""

import itertools
import json
import os
import pathlib
import queue
import subprocess
import threading
import time

from machine import wait_until

PROTOCOL_VERSION = "2025-11-25"


class McpServer:
    """host-tools-mcp: lists the registered tools and calls them."""

    def __init__(self, program, tmpdir):
        self.process = subprocess.Popen(
            [program], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            env={**os.environ, "TMPDIR": str(tmpdir)})
        self.messages = queue.Queue()
        self.ids = itertools.count(1)
        threading.Thread(target=self._read, daemon=True).start()
        self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "router-vm-test", "version": "0"},
        })
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self):
        for line in self.process.stdout:
            self.messages.put(json.loads(line))

    def _send(self, message):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def request(self, method, params=None, timeout=60):
        request_id = next(self.ids)
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method,
                    **({} if params is None else {"params": params})})
        deadline = time.monotonic() + timeout
        while True:
            try:
                message = self.messages.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise TimeoutError(f"no answer to {method} in {timeout}s") from None
            if message.get("id") == request_id:
                assert "error" not in message, f"{method} failed: {message}"
                return message["result"]

    def tools(self):
        return {tool["name"] for tool in self.request("tools/list")["tools"]}

    def wait_for_new_tool(self, known, timeout=60):
        """The name of the one tool registered besides `known`."""
        def new_tools():
            return self.tools() - known
        new = wait_until(new_tools, timeout, 0.5, "a newly registered tool")
        assert len(new) == 1, f"expected one new tool, got {sorted(new)}"
        return next(iter(new))

    def call(self, name, **arguments):
        return self.request("tools/call", {"name": name, "arguments": arguments})

    def stop(self):
        self.process.kill()
        self.process.wait()


def start_broker(program, tmpdir):
    broker = subprocess.Popen(
        [program],
        # Stays up for the whole test even while no runner is connected.
        env={**os.environ, "TMPDIR": str(tmpdir), "HOST_TOOLS_MCP_BROKER_IDLE_MS": "3600000"})
    socket = pathlib.Path(tmpdir) / "host-tools-mcp" / "broker.sock"
    wait_until(socket.exists, 30, 0.2, "the broker's socket")
    return broker


def ssh_mcp(program, ssh_args, command, tmpdir, log, stdin=""):
    """`ssh-mcp SSH_ARGS -- COMMAND` as run on the laptop; the running process.
    stdin is written to the remote command, then closed."""
    process = subprocess.Popen(
        [program, *ssh_args, "--", command],
        stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT, text=True,
        env={**os.environ, "TMPDIR": str(tmpdir)})
    process.stdin.write(stdin)
    process.stdin.close()
    return process
