"""A minimal QEMU machine driver: serial console, HMP monitor and SSH."""

import pathlib
import re
import socket
import subprocess
import sys
import threading
import time
import uuid


def free_port(kind=socket.SOCK_STREAM):
    with socket.socket(socket.AF_INET, kind) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_until(predicate, timeout, interval=1.0, what="condition"):
    """Poll predicate() until it returns a truthy value; return that value."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise TimeoutError(f"timed out after {timeout}s waiting for {what}")
        time.sleep(interval)


class Console:
    """Collects a machine's serial output and lets callers wait for patterns."""

    def __init__(self, stream, name):
        self._buffer = b""
        self._closed = False
        self._cond = threading.Condition()
        self._name = name
        threading.Thread(target=self._pump, args=(stream,), daemon=True).start()

    def _pump(self, stream):
        pending = b""
        for chunk in iter(lambda: stream.read1(4096), b""):
            with self._cond:
                self._buffer += chunk
                self._cond.notify_all()
            pending += chunk
            *lines, pending = pending.split(b"\n")
            for line in lines:
                text = line.decode(errors="replace").rstrip("\r")
                print(f"[{self._name}] {text}", file=sys.stderr, flush=True)
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def position(self):
        with self._cond:
            return len(self._buffer)

    def text(self, start, end):
        with self._cond:
            return self._buffer[start:end].decode(errors="replace")

    def wait_for(self, pattern, timeout, start=0):
        regex = re.compile(pattern.encode())
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                match = regex.search(self._buffer, start)
                if match:
                    return match
                if self._closed:
                    raise RuntimeError(f"{self._name}: console closed while waiting for {pattern!r}")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"{self._name}: no {pattern!r} on the console after {timeout}s")
                self._cond.wait(remaining)


class Machine:
    """A running QEMU process with a serial console on stdio and an HMP
    monitor on a unix socket."""

    def __init__(self, name, args, workdir):
        self.name = name
        self.monitor_path = pathlib.Path(workdir) / f"{name}.monitor"
        command = [
            *args,
            "-display", "none",
            "-serial", "stdio",
            "-monitor", f"unix:{self.monitor_path},server=on,wait=off",
        ]
        print(f"[{name}] starting: {' '.join(command)}", file=sys.stderr, flush=True)
        self.process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.console = Console(self.process.stdout, name)

    def send(self, text):
        self.process.stdin.write(text.encode())
        self.process.stdin.flush()

    def hmp(self, command, timeout=30):
        def connect():
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(str(self.monitor_path))
                return s
            except OSError:
                return None

        sock = wait_until(connect, timeout, 0.2, f"{self.name} monitor socket")
        with sock:
            sock.settimeout(timeout)
            read_until_prompt(sock)
            sock.sendall(command.encode() + b"\n")
            return read_until_prompt(sock)

    def stop(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()

    # --- serial shell (for machines without SSH access) ---

    def activate_shell(self, timeout=300, start=0):
        """Open the serial shell and wait until the boot has finished."""
        self.console.wait_for(r"Please press Enter to activate this console", timeout, start)
        mark = self.console.position()
        self.send("\n")
        self.console.wait_for(r"root@\S+:\S*# ", 60, mark)
        self.shell("dmesg -n 1", timeout=60)
        # procd logs this once every init script has been started.
        self.shell("while ! logread | grep -q 'init complete'; do sleep 1; done", timeout=timeout)

    def shell(self, command, timeout=60, check=True):
        """Run a command on the serial shell; return its output.

        BusyBox ash echoes the input even with `stty -echo`, so the output
        is framed by markers that printf assembles from two parts: the
        echoed command line never contains the assembled marker.
        """
        begin, end = uuid.uuid4().hex, uuid.uuid4().hex
        mark = self.console.position()
        self.send(
            f"{{ printf '%s%s\\n' B {begin}\n{command.strip()}\n}}; "
            f"printf '%s%s:%s\\n' E {end} $?\n")
        start = self.console.wait_for(rf"B{begin}\r?\n", timeout, mark)
        finish = self.console.wait_for(rf"E{end}:(\d+)", timeout, start.end())
        output = self.console.text(start.end(), finish.start()).replace("\r", "")
        code = int(finish.group(1))
        if check and code != 0:
            raise AssertionError(f"{self.name}: `{command}` failed ({code}):\n{output}")
        return output


def read_until_prompt(sock):
    data = b""
    while not data.endswith(b"(qemu) "):
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    return data.decode(errors="replace")


class Ssh:
    """SSH to a machine through a QEMU host forward."""

    def __init__(self, key, port):
        self.key = key
        self.port = port

    def args(self, *options):
        return [
            "ssh", "-F", "/dev/null", "-i", str(self.key), "-p", str(self.port),
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            *options, "root@127.0.0.1",
        ]

    def run(self, command, stdin=None, check=True, timeout=120, options=()):
        result = subprocess.run(
            [*self.args("-o", "LogLevel=ERROR", *options), command],
            input=stdin, capture_output=True, timeout=timeout, check=False,
            text=isinstance(stdin, str) or stdin is None,
        )
        if check and result.returncode != 0:
            raise AssertionError(
                f"ssh `{command}` failed ({result.returncode}):\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}")
        return result

    def __call__(self, command, **kwargs):
        return self.run(command, **kwargs).stdout

    def wait(self, timeout=300):
        def ready():
            try:
                return self.run("true", check=False, timeout=30).returncode == 0
            except subprocess.TimeoutExpired:
                return False

        wait_until(ready, timeout, 2, f"SSH on port {self.port}")
