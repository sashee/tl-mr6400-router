"""The impersonated internet of the timesync and flash tests.

The router's control program runs its real, built-in provider list and upgrade source. The
tests impersonate all of it, the way an attacker on the path would have to: in a network
namespace of their own (`enter_namespace`), they bind every DoH server's real addresses and
a few test addresses to the loopback device, serve DoH (doh_server.py), NTS (chrony) and the
repository host with its file host (github_server.py) there, with certificates of a test CA
(pki.sh), and answer the NTS and repository names with those addresses. A QEMU machine's
user network carries the router's TCP and UDP to sockets in that namespace. The router
trusts the test CA only where a test says so (--ca).

NTS servers (chronyd), by the last byte of their addresses 192.0.2.N and 2001:db8::N:
  10 good       11 expired certificate    12 redirects NTP to ntp.redirect.test
  13 30 s ahead 14 in 2021 (before the floor)
The repository host and its file host: 20 and 21.

The test's config names the programs (ip, python with h2, chronyd, chronyc), the servers
(dohServer, githubServer), the certificates (pki), the file host's name (githubFilesHost)
and, in its expectations, the providers (timeSync) and the upgrade source (upgrade).
"""

import json
import os
import pathlib
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "vm"))

from machine import wait_until  # noqa: E402

NTS_SERVERS = {"good": 10, "expired": 11, "redirect": 12, "skewed": 13, "past": 14}
REDIRECT = "ntp.redirect.test"
GITHUB, FILES = 20, 21


def enter_namespace(unshare):
    """Re-run this test in a user and network namespace of its own, where binding the
    providers' addresses and ports below 1024 is allowed."""
    if os.environ.get("INTERNET_IN_NAMESPACE") != "1":
        os.execve(unshare, [unshare, "--user", "--map-root-user", "--net", sys.executable, "-u", *sys.argv],
                  {**os.environ, "INTERNET_IN_NAMESPACE": "1"})


def v4(n):
    return f"192.0.2.{n}"


def v6(n):
    return f"2001:db8::{n}"


def sh(*command):
    subprocess.run(command, check=True)


class Internet:
    """The servers, their state file and their logs, in `work`. `nts` names the NTS servers
    to run (keys of NTS_SERVERS)."""

    def __init__(self, config, work, nts=tuple(NTS_SERVERS)):
        self.config = config
        self.work = pathlib.Path(work)
        self.nts_servers = {name: NTS_SERVERS[name] for name in nts}
        expect = config["expectations"]
        self.doh = expect["timeSync"]["doh"]
        self.nts = expect["timeSync"]["nts"]
        self.upgrade = expect["upgrade"]
        self.files_host = config["githubFilesHost"]
        self.pki = pathlib.Path(config["pki"])
        self.state_file = self.work / "internet-state.json"
        self.doh_log = self.work / "doh.log"
        self.github_log = self.work / "github.log"
        self.run = self.work / "run"  # chronyc sockets: chronyd wants a private directory
        self.processes = []
        self.state = {"github": {"refs": {}, "releases": {}, "mode": "good"}}

    # --- state ---------------------------------------------------------------

    def _write_state(self):
        temporary = self.state_file.with_suffix(".new")
        temporary.write_text(json.dumps(self.state))
        temporary.rename(self.state_file)

    def set_state(self, nts=None, modes=None):
        """Every NTS name to the good server, except `nts` {name: server}; DoH server `modes`."""
        servers = {s["host"]: "good" for s in self.nts} | (nts or {})
        answers = {name: {"A": [v4(NTS_SERVERS[s])], "AAAA": [v6(NTS_SERVERS[s])]} for name, s in servers.items()}
        answers[REDIRECT] = {"A": [v4(NTS_SERVERS["redirect"])], "AAAA": [v6(NTS_SERVERS["redirect"])]}
        answers[self.upgrade["host"]] = {"A": [v4(GITHUB)], "AAAA": [v6(GITHUB)]}
        answers[self.files_host] = {"A": [v4(FILES)], "AAAA": [v6(FILES)]}
        self.state.update(answers=answers, modes=modes or {})
        self._write_state()

    def set_github(self, branch_commit=None, releases=None, mode="good"):
        """The commit the upgrade's branch points at (none: the branch does not exist), the
        releases {commit: file path} (published as build-<commit>), the mode."""
        branch = f"refs/heads/{self.upgrade['branch']}"
        self.state["github"] = {
            "refs": {branch: branch_commit} if branch_commit else {},
            "releases": {f"build-{commit}": str(path) for commit, path in (releases or {}).items()},
            "mode": mode,
        }
        self._write_state()

    # --- servers -------------------------------------------------------------

    def _start(self, name, command):
        log = open(self.work / f"{name}.out", "w")
        self.processes.append((name, subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)))

    def _chrony_config(self, name, n):
        cert = "nts-expired" if name == "expired" else "nts-good"
        lines = [
            f"bindaddress {v4(n)}", f"bindaddress {v6(n)}", "local stratum 2", "manual", "allow all",
            f"ntsserverkey {self.pki}/{cert}.key", f"ntsservercert {self.pki}/{cert}.pem", "ntsprocesses 0",
            f"ntsdumpdir {self.work}/{name}", f"pidfile {self.work}/{name}.pid", "cmdport 0",
            f"bindcmdaddress {self.run}/{name}.sock",
        ]
        if name == "redirect":
            lines.append(f"ntsntpserver {REDIRECT}")
        (self.work / name).mkdir()
        path = self.work / f"{name}.conf"
        path.write_text("\n".join(lines) + "\n")
        return path

    def chronyc(self, name, command):
        return subprocess.run([self.config["chronyc"], "-h", str(self.run / f"{name}.sock"), command],
                              capture_output=True, text=True, env={**os.environ, "TZ": "UTC"}, check=False)

    def start(self):
        ip = self.config["ip"]
        sh(ip, "link", "set", "lo", "up")
        addresses = [a for s in self.doh for a in s["addresses"]]
        addresses += [f(n) for n in [*self.nts_servers.values(), GITHUB, FILES] for f in (v4, v6)]
        for address in addresses:
            if ":" in address:
                sh(ip, "-6", "addr", "add", f"{address}/128", "dev", "lo", "nodad")
            else:
                sh(ip, "addr", "add", f"{address}/32", "dev", "lo")

        self.set_state()
        doh = self.work / "doh.json"
        doh.write_text(json.dumps({
            "providers": self.doh, "state": str(self.state_file), "log": str(self.doh_log),
            "ready": str(self.work / "doh-ready"),
            "certs": {mode: [str(self.pki / f"doh-{mode}.pem"), str(self.pki / f"doh-{mode}.key")]
                      for mode in ["good", "expired", "untrusted"]},
        }))
        self._start("doh", [self.config["python"], "-u", self.config["dohServer"], str(doh)])
        github = self.work / "github.json"
        github.write_text(json.dumps({
            "host": self.upgrade["host"], "files": self.files_host, "repository": self.upgrade["repository"],
            "addresses": [f(n) for n in [GITHUB, FILES] for f in (v4, v6)],
            "state": str(self.state_file), "log": str(self.github_log), "ready": str(self.work / "github-ready"),
            "certs": {mode: [str(self.pki / f"github-{mode}.pem"), str(self.pki / f"github-{mode}.key")]
                      for mode in ["good", "expired"]},
        }))
        self._start("github", [self.config["python"], "-u", self.config["githubServer"], str(github)])

        self.run.mkdir(mode=0o700)
        for name, n in self.nts_servers.items():
            self._start(name, [self.config["chronyd"], "-d", "-x", "-U", "-u", "root",
                               "-f", str(self._chrony_config(name, n))])
        for ready in ["doh-ready", "github-ready"]:
            wait_until(lambda r=ready: (self.work / r).exists(), 60, 0.2, ready)
        wait_until(lambda: all(self.chronyc(n, "tracking").returncode == 0 for n in self.nts_servers),
                   60, 0.5, "chronyd")
        ahead = time.strftime("%H:%M:%S %b %d %Y", time.gmtime(time.time() + 30))
        for name, when in [("skewed", ahead), ("past", "00:00:00 Jun 01 2021")]:
            if name in self.nts_servers:
                result = self.chronyc(name, f"settime {when}")
                assert result.returncode == 0 and "200 OK" in result.stdout, result

    def stop(self):
        for _, process in self.processes:
            process.kill()

    def report(self):
        """The last lines of every server's output and log, for a failed test."""
        for name, _ in self.processes:
            print(f"--- {name} output (last lines)")
            print("\n".join((self.work / f"{name}.out").read_text().splitlines()[-20:]))
        for name, path in [("DoH", self.doh_log), ("GitHub", self.github_log)]:
            print(f"--- {name} log (last lines)")
            print("\n".join(path.read_text().splitlines()[-30:]) if path.exists() else "(none)")

    # --- logs ----------------------------------------------------------------

    @staticmethod
    def _events(path, since):
        lines = path.read_text().splitlines() if path.exists() else []
        return [json.loads(line) for line in lines[since:]]

    def doh_events(self, since=0):
        return self._events(self.doh_log, since)

    def doh_mark(self):
        return len(self.doh_events())

    def queries(self, since):
        return [e for e in self.doh_events(since) if e["event"] == "query"]

    def github_events(self, since=0):
        return self._events(self.github_log, since)

    def github_mark(self):
        return len(self.github_events())
