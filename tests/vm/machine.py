"""A minimal QEMU machine driver: serial console, HMP monitor and SSH."""

import fcntl
import os
import pathlib
import pty
import re
import select
import socket
import struct
import subprocess
import sys
import termios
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


class Terminal:
    """An interactive SSH login in a pseudo-terminal, what `ssh root@router`
    gives a person: a login shell with line editing. Use it in a `with`
    statement; leaving it logs out without running anything."""

    UP = "\x1b[A"
    # The shell's prompt (PS1 of OpenWrt's /etc/profile).
    PROMPT = re.compile(r"\S+@\S+:\S*# ")
    # Escape sequences, bell and backspace: they move the cursor, beep or
    # change how text looks, but write no text.
    CONTROL = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\a]*\a|[\a\b]")

    def __init__(self, ssh, timeout=60):
        master, slave = pty.openpty()
        # Wide enough that no command line wraps.
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 200, 0, 0))
        # TERM=vt100: no window title escape sequence in the prompt.
        self.process = subprocess.Popen(
            ssh.args("-tt", "-o", "LogLevel=ERROR"),
            stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
            env={**os.environ, "TERM": "vt100"})
        os.close(slave)
        self._master = master
        self._output = b""
        try:
            self._wait(self._at_prompt, timeout, "prompt after logging in")
        except BaseException:
            self.close(log_out=False)
            raise
        self.prompt = self.line()

    def __enter__(self):
        return self

    def __exit__(self, error, *_):
        # After a failure, only clean up: logging out could fail too and
        # hide the first error.
        self.close(log_out=error is None)

    def line(self):
        """The text of the line the cursor is on."""
        last = self._output.rsplit(b"\n", 1)[-1]
        return self.CONTROL.sub(b"", last).rsplit(b"\r", 1)[-1].decode(errors="replace")

    def type(self, keys):
        os.write(self._master, keys.encode())

    def run(self, command, timeout=60):
        """Type a command and Enter; wait for the next prompt."""
        mark = len(self._output)
        self.type(command + "\r")
        self._wait(lambda: b"\n" in self._output[mark:] and self._at_prompt(), timeout,
                   f"prompt after `{command}`")

    def wait_for_input(self, expected, timeout=10):
        """Wait until the command line being edited is `expected`."""
        self._wait(lambda: self.line() == self.prompt + expected, timeout,
                   f"command line {expected!r}")

    def close(self, log_out=True, timeout=30):
        """Drop the command line being edited (Ctrl-C), log out (Ctrl-D on
        the empty line: nothing goes into the history) and wait for ssh to
        exit; without log_out, just end ssh."""
        try:
            if log_out and self.process.poll() is None:
                mark = len(self._output)
                self.type("\x03")
                self._wait(lambda: b"\n" in self._output[mark:] and self._at_prompt(), timeout,
                           "prompt after Ctrl-C")
                self.type("\x04")
                deadline = time.monotonic() + timeout
                while self._read(deadline - time.monotonic()):
                    pass
                self.process.wait(max(deadline - time.monotonic(), 1))
        finally:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait()
            os.close(self._master)

    def _at_prompt(self):
        return self.PROMPT.fullmatch(self.line())

    def _read(self, timeout):
        """Add what arrives within `timeout` to the output; False when
        nothing did or ssh has exited."""
        if timeout <= 0 or not select.select([self._master], [], [], timeout)[0]:
            return False
        try:
            chunk = os.read(self._master, 4096)
        except OSError:  # EIO: ssh has exited, the terminal is closed
            chunk = b""
        self._output += chunk
        return bool(chunk)

    def _wait(self, condition, timeout, what):
        deadline = time.monotonic() + timeout
        while not condition():
            if not self._read(deadline - time.monotonic()):
                raise TimeoutError(
                    f"no {what} after {timeout}s (ssh exited: {self.process.poll() is not None}); "
                    f"the terminal's line: {self.line()!r}; output:\n"
                    f"{self._output.decode(errors='replace')}")
