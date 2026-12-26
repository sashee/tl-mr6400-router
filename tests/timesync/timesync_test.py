"""Time sync test: the control program of the QEMU (malta) image against impersonated
providers.

The router runs its real, built-in provider list. The test impersonates all of it, the way
an attacker on the path would have to: in a network namespace of its own, it binds every
DoH server's real addresses and a few NTS server addresses to the loopback device, serves
DoH (doh_server.py, HTTP/2) and NTS (chrony) there with certificates of a test CA, and
answers the NTS server names with those addresses. The router's WAN is QEMU's user network,
which carries the router's TCP and UDP, over IPv4 and IPv6, to sockets in that namespace.
The router trusts the test CA only where the test says so (--ca).

The router's WAN has IPv4 only, like the carrier's. IPv6 (preferred, and the fallback to
IPv4 when IPv6 gets no answer) is tested with the program built for the build machine, run in
the test's namespace: QEMU's user network completes IPv6 TCP handshakes but does not deliver
the guest's TCP data (QEMU 11.1), so the router's own binary cannot be tested over IPv6.

NTS servers (chronyd), by the last byte of their addresses 192.0.2.N and 2001:db8::N:
  10 good       11 expired certificate    12 redirects NTP to ntp.redirect.test
  13 30 s ahead 14 in 2021 (before the floor)

Usage: timesync_test.py CONFIG.json
"""

import gzip
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

CONFIG = json.loads(pathlib.Path(sys.argv[1]).read_text())

# Everything runs in a user and network namespace of its own, where binding the providers'
# addresses and ports below 1024 is allowed.
if os.environ.get("TIMESYNC_IN_NAMESPACE") != "1":
    os.execve(CONFIG["unshare"], [CONFIG["unshare"], "--user", "--map-root-user", "--net",
                                  sys.executable, "-u", *sys.argv],
              {**os.environ, "TIMESYNC_IN_NAMESPACE": "1"})

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "vm"))

from harness import assert_equal, run_tests  # noqa: E402
from machine import Machine, Ssh, free_port, wait_until  # noqa: E402

EXPECT = CONFIG["expectations"]
DOH = EXPECT["timeSync"]["doh"]
NTS = EXPECT["timeSync"]["nts"]
OPERATOR = {s["host"]: s["operator"] for s in DOH + NTS}
IMAGE_DIR = pathlib.Path(CONFIG["image"])
KERNEL = next(IMAGE_DIR.glob("*-vmlinux.elf"))
ROOTFS = next(IMAGE_DIR.glob("*-rootfs-squashfs.img.gz"))
PKI = pathlib.Path(CONFIG["pki"])
WORK = pathlib.Path(tempfile.mkdtemp())
KEY = WORK / "id_ed25519"
shutil.copy(CONFIG["testKey"], KEY)
KEY.chmod(0o600)
SSH_PORT = free_port()
STATE = WORK / "doh-state.json"
DOH_LOG = WORK / "doh.log"
RUN = WORK / "run"  # chronyc sockets: chronyd wants a private directory
ROUTER_CA = "/tmp/timesync-test-ca.pem"
REDIRECT = "ntp.redirect.test"
SERVERS = {"good": 10, "expired": 11, "redirect": 12, "skewed": 13, "past": 14}
PINNED = ["dns.google/time.cloudflare.com", "dns10.quad9.net/nts.netnod.se"]
PROCESSES = []
STATE_DOC = {}


def v4(n):
    return f"192.0.2.{n}"


def v6(n):
    return f"2001:db8::{n}"


def sh(*command):
    subprocess.run(command, check=True)


# --- the impersonated internet -------------------------------------------------

def set_state(nts=None, modes=None):
    """Every NTS name to the good server, except `nts` {name: server}; DoH server `modes`."""
    servers = {s["host"]: "good" for s in NTS} | (nts or {})
    answers = {name: {"A": [v4(SERVERS[s])], "AAAA": [v6(SERVERS[s])]} for name, s in servers.items()}
    answers[REDIRECT] = {"A": [v4(SERVERS["redirect"])], "AAAA": [v6(SERVERS["redirect"])]}
    STATE_DOC.update(answers=answers, modes=modes or {})
    temporary = STATE.with_suffix(".new")
    temporary.write_text(json.dumps(STATE_DOC))
    temporary.rename(STATE)


def chrony_config(name, n):
    cert = "nts-expired" if name == "expired" else "nts-good"
    lines = [
        f"bindaddress {v4(n)}", f"bindaddress {v6(n)}", "local stratum 2", "manual", "allow all",
        f"ntsserverkey {PKI}/{cert}.key", f"ntsservercert {PKI}/{cert}.pem", "ntsprocesses 0",
        f"ntsdumpdir {WORK}/{name}", f"pidfile {WORK}/{name}.pid", "cmdport 0",
        f"bindcmdaddress {RUN}/{name}.sock",
    ]
    if name == "redirect":
        lines.append(f"ntsntpserver {REDIRECT}")
    (WORK / name).mkdir()
    path = WORK / f"{name}.conf"
    path.write_text("\n".join(lines) + "\n")
    return path


def chronyc(name, command):
    return subprocess.run([CONFIG["chronyc"], "-h", str(RUN / f"{name}.sock"), command],
                          capture_output=True, text=True, env={**os.environ, "TZ": "UTC"}, check=False)


def start(name, command):
    log = open(WORK / f"{name}.out", "w")
    PROCESSES.append((name, subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)))


def start_internet():
    ip = CONFIG["ip"]
    sh(ip, "link", "set", "lo", "up")
    addresses = [a for s in DOH for a in s["addresses"]]
    addresses += [f(n) for n in SERVERS.values() for f in (v4, v6)]
    for address in addresses:
        if ":" in address:
            sh(ip, "-6", "addr", "add", f"{address}/128", "dev", "lo", "nodad")
        else:
            sh(ip, "addr", "add", f"{address}/32", "dev", "lo")

    set_state()
    config = WORK / "doh.json"
    config.write_text(json.dumps({
        "providers": DOH, "state": str(STATE), "log": str(DOH_LOG), "ready": str(WORK / "doh-ready"),
        "certs": {mode: [str(PKI / f"doh-{mode}.pem"), str(PKI / f"doh-{mode}.key")]
                  for mode in ["good", "expired", "untrusted"]},
    }))
    start("doh", [CONFIG["python"], "-u", CONFIG["dohServer"], str(config)])

    RUN.mkdir(mode=0o700)
    for name, n in SERVERS.items():
        start(name, [CONFIG["chronyd"], "-d", "-x", "-U", "-u", "root", "-f", str(chrony_config(name, n))])
    wait_until(lambda: (WORK / "doh-ready").exists(), 60, 0.2, "the DoH servers")
    wait_until(lambda: all(chronyc(n, "tracking").returncode == 0 for n in SERVERS), 60, 0.5, "chronyd")
    ahead = time.strftime("%H:%M:%S %b %d %Y", time.gmtime(time.time() + 30))
    for name, when in [("skewed", ahead), ("past", "00:00:00 Jun 01 2021")]:
        result = chronyc(name, f"settime {when}")
        assert result.returncode == 0 and "200 OK" in result.stdout, result


def doh_events(since=0):
    lines = DOH_LOG.read_text().splitlines() if DOH_LOG.exists() else []
    return [json.loads(line) for line in lines[since:]]


def doh_mark():
    return len(doh_events())


def queries(since):
    return [e for e in doh_events(since) if e["event"] == "query"]


# --- the router -----------------------------------------------------------------

def pristine_disk():
    disk = WORK / "router.img"
    with gzip.open(ROOTFS) as src, open(disk, "wb") as dst:
        shutil.copyfileobj(src, dst)
    return disk


def router_args():
    lan = (f"user,id=lan,ipv6=off,net=192.168.1.0/24,host=192.168.1.2,dhcpstart=192.168.1.240,"
           f"hostfwd=tcp:127.0.0.1:{SSH_PORT}-192.168.1.1:22")
    # The LTE stand-in: IPv4 by DHCP like the carrier's; IPv6 (QEMU's default prefix,
    # fec0::/64, gateway fec0::2) only where a test adds it. Naming one family switches the
    # other off unless it is named too.
    wan = "user,id=wan,ipv4=on,ipv6=on"
    return [
        CONFIG["qemu"], "-M", "malta", "-m", "256",
        "-kernel", str(KERNEL), "-append", "root=/dev/sda console=ttyS0",
        "-drive", f"file={pristine_disk()},format=raw,if=ide", "-nic", "none",
        "-netdev", lan, "-device", "e1000,netdev=lan",
        "-netdev", wan, "-device", "e1000,netdev=wan",
        "-netdev", "user,id=unused,restrict=on", "-device", "e1000,netdev=unused",
    ]


ROUTER = {}


def ssh(command, **kwargs):
    return ROUTER["ssh"](command, **kwargs)


def run(command, timeout=300):
    return ROUTER["ssh"].run(command, check=False, timeout=timeout)


def once(*options, ca=True, sets=PINNED, dry_run=True):
    """`router-control --once` on the router: (exit code, output)."""
    arguments = (["--ca", ROUTER_CA] if ca else []) + ["--once"] + (["--dry-run"] if dry_run else [])
    for s in sets:
        arguments += ["--set", s]
    result = run(" ".join(["router-control", *arguments, *options]))
    print(result.stderr, end="")
    return result.returncode, result.stderr


def log_lines():
    return [line for line in ssh("logread").splitlines() if "router-control[" in line]


def router_clock():
    return int(ssh("date +%s").strip())


def set_router_clock(epoch):
    ssh(f"date -u -s '{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(epoch))}' >/dev/null")


def clock_is_right():
    return abs(router_clock() - time.time()) <= 3


def restart_service():
    mark = len(log_lines())
    ssh("/etc/init.d/router-control restart")
    return mark


def wait_for_log(pattern, since, timeout):
    def found():
        return next((line for line in log_lines()[since:] if pattern in line), None)
    try:
        return wait_until(found, timeout, 1, f"{pattern!r} in the log")
    except TimeoutError:
        print("router log:\n" + "\n".join(ssh("logread").splitlines()[-40:]))
        raise


# --- tests ----------------------------------------------------------------------

def test_boots():
    start_internet()
    machine = Machine("router", router_args(), WORK)
    ROUTER.update(machine=machine, ssh=Ssh(KEY, SSH_PORT))
    ROUTER["ssh"].wait(timeout=900)
    ssh("while ! logread | grep -q 'init complete'; do sleep 1; done", timeout=300)
    ROUTER["ssh"].run(f"cat > {ROUTER_CA}", stdin=(PKI / "ca.pem").read_text())


def test_built_in_ntp_is_off():
    assert_equal(ssh("uci get system.ntp.enabled").strip(), "0", "system.ntp.enabled")
    assert_equal(run("pidof ntpd").stdout.strip(), "", "ntpd processes")
    services = json.loads(ssh("ubus call service list '{\"name\": \"sysntpd\"}'") or "{}")
    running = [i for s in services.values() for i in s.get("instances", {}).values() if i.get("running")]
    assert not running, f"sysntpd runs: {services}"


def test_control_program_is_a_respawning_service():
    services = json.loads(ssh("ubus call service list '{\"name\": \"router-control\", \"verbose\": true}'"))
    instance = services["router-control"]["instances"]["instance1"]
    assert instance["running"], instance
    assert_equal(instance["command"], ["/usr/sbin/router-control"], "command")
    # Restarted a minute after it exits, without limit.
    assert_equal(instance["respawn"], {"threshold": 3600, "timeout": 60, "retry": 0}, "respawn")


def test_impersonated_providers_are_not_trusted_without_the_test_ca():
    # The service started at boot, trusting only the built-in CAs.
    wait_for_log("UnknownIssuer", 0, 240)
    ssh("/etc/init.d/router-control stop")
    code, output = once(ca=False)
    assert code != 0 and "invalid peer certificate: UnknownIssuer" in output, output


def test_pinned_sets_use_their_own_doh_server_and_post_quantum_tls():
    set_state()
    mark = doh_mark()
    code, output = once()
    assert_equal(code, 0, "exit code")
    assert "would step the clock by" in output, output
    for host in ["dns.google", "dns10.quad9.net"]:
        assert f"DoH {host} at " in output and "(TLSv1_3, X25519MLKEM768, h2)" in output, output
    asked = {(q["name"], q["type"], q["provider"]) for q in queries(mark)}
    assert_equal(asked, {
        ("time.cloudflare.com", "AAAA", "dns.google"), ("time.cloudflare.com", "A", "dns.google"),
        ("nts.netnod.se", "AAAA", "dns10.quad9.net"), ("nts.netnod.se", "A", "dns10.quad9.net"),
    }, "DNS queries (name, type, DoH server)")
    for q in queries(mark):
        assert (q["method"], q["path"], q["content_type"]) == ("POST", "/dns-query", "application/dns-message"), q
    sessions = [e for e in doh_events(mark) if e["event"] == "tls"]
    assert sessions and all((e["version"], e["alpn"]) == ("TLSv1.3", "h2") for e in sessions), sessions
    # The router has no IPv6 on its WAN, like on the carrier: IPv4 is used.
    assert all(e["family"] == "ipv4" for e in sessions), sessions


def failing(state, expected):
    set_state(**state)
    code, output = once()
    set_state()
    assert code != 0, output
    assert expected in output, f"{expected!r} not in:\n{output}"
    return output


def test_an_expired_nts_certificate_fails_the_run():
    failing({"nts": {"nts.netnod.se": "expired"}},
            "set 2: NTS-KE nts.netnod.se: the certificate was not valid at the reported time")


def test_an_expired_doh_certificate_fails_the_run():
    output = failing({"modes": {"dns10.quad9.net": "expired"}},
                     "set 2: DoH dns10.quad9.net: the certificate was not valid at the reported time")
    assert "certificate expired" in output, output


def test_an_untrusted_doh_certificate_fails_the_run():
    failing({"modes": {"dns10.quad9.net": "untrusted"}}, "invalid peer certificate: UnknownIssuer")


def test_tls_1_2_is_refused():
    failing({"modes": {"dns10.quad9.net": "tls12"}}, "TLS with dns10.quad9.net")


def test_a_doh_server_without_http2_is_refused():
    failing({"modes": {"dns10.quad9.net": "http1"}}, "does not offer HTTP/2")


def test_a_refused_doh_stream_is_retried():
    set_state(modes={"dns10.quad9.net": "refuse-second"})
    mark = doh_mark()
    code, output = once()
    set_state()
    assert_equal(code, 0, f"exit code ({output})")
    events = doh_events(mark)
    assert any(e["event"] == "refused" and e["provider"] == "dns10.quad9.net" for e in events), events
    asked = {(q["name"], q["type"]) for q in queries(mark) if q["provider"] == "dns10.quad9.net"}
    assert_equal(asked, {("nts.netnod.se", "AAAA"), ("nts.netnod.se", "A")}, "answered queries")


def test_an_nts_redirect_is_followed():
    set_state(nts={"nts.netnod.se": "redirect"})
    mark = doh_mark()
    code, output = once()
    set_state()
    assert_equal(code, 0, f"exit code ({output})")
    assert f"{REDIRECT} (the NTP server of nts.netnod.se) is" in output, output
    assert f"NTP {v4(SERVERS['redirect'])}:123" in output, output
    assert any(q["name"] == REDIRECT and q["provider"] == "dns10.quad9.net" for q in queries(mark))


def ntp_offset(output, server):
    """The offset `once` printed for the NTS server `server` (a key of SERVERS), in seconds."""
    match = re.search(rf"NTP {re.escape(v4(SERVERS[server]))}:123: offset ([+-]\d+\.\d+) s", output)
    assert match, output
    return float(match.group(1))


def test_offsets_that_disagree_fail_the_run():
    before = router_clock()
    output = failing({"nts": {"nts.netnod.se": "skewed"}}, "the offsets do not agree within 10.000 s")
    # The router's clock is itself off by a second or so, which every offset includes: only the
    # difference to the good server's is the skewed server's 30 s.
    skew = ntp_offset(output, "skewed") - ntp_offset(output, "good")
    assert 28 < skew < 32, f"skew {skew:+.3f} s ({output})"
    assert abs(router_clock() - before) < 60


def test_a_time_before_the_floor_fails_the_run():
    output = failing({"nts": {"nts.netnod.se": "past"}}, "before the earliest believable time")
    assert str(EXPECT["floor"]) in output, output
    # The floor is checked before the certificates (which were valid in 2021).
    assert "not valid at the reported time" not in output, output


def test_a_set_taking_more_than_a_minute_fails_the_run():
    started = time.monotonic()
    failing({"modes": {"dns10.quad9.net": "hang"}}, "set 2: took more than 60 s")
    took = time.monotonic() - started
    assert 60 <= took < 120, f"took {took:.0f} s"


def host_once(*options):
    """The program built for the build machine, `--once --dry-run` with the pinned sets, in the
    test's namespace (where IPv6 works): (exit code, output, seconds taken)."""
    command = [CONFIG["hostControl"], "--ca", str(PKI / "ca.pem"), "--once", "--dry-run"]
    for s in PINNED:
        command += ["--set", s]
    started = time.monotonic()
    result = subprocess.run([*command, *options], capture_output=True, text=True, timeout=300, check=False)
    print(result.stderr, end="")
    return result.returncode, result.stderr, time.monotonic() - started


def blackhole(rule):
    """Silently drop the packets `rule` matches as they arrive, in the test's namespace (until
    `nft delete table inet blackhole`): no error reaches the sender, it just gets no answer."""
    sh(CONFIG["nft"], "add table inet blackhole")
    sh(CONFIG["nft"], "add chain inet blackhole in { type filter hook input priority 0; }")
    sh(CONFIG["nft"], f"add rule inet blackhole in {rule} drop")


def test_ipv6_is_preferred():
    mark = doh_mark()
    code, output, _ = host_once()
    assert_equal(code, 0, f"exit code ({output})")
    assert "DoH dns.google at [2001:4860:4860::8888]:443" in output, output
    assert f"NTS-KE time.cloudflare.com at [{v6(SERVERS['good'])}]:4460" in output, output
    assert f"NTP [{v6(SERVERS['good'])}]:123" in output, output
    sessions = [e for e in doh_events(mark) if e["event"] == "tls"]
    assert sessions and all(e["family"] == "ipv6" for e in sessions), sessions


def test_udp_falls_back_to_ipv4_when_ipv6_gets_no_answer():
    # The NTP replies over IPv6 are lost; NTS-KE over IPv6 still works. The redirect gives the
    # NTP server's name, which resolves to both families (without it, the NTP server is the
    # NTS-KE server's address, RFC 8915, and there is nothing to fall back to).
    set_state(nts={"time.cloudflare.com": "redirect", "nts.netnod.se": "redirect"})
    blackhole("meta nfproto ipv6 udp sport 123")
    try:
        code, output, took = host_once()
    finally:
        set_state()
        sh(CONFIG["nft"], "delete table inet blackhole")
    assert_equal(code, 0, f"exit code ({output})")
    assert f"NTS-KE nts.netnod.se at [{v6(SERVERS['redirect'])}]:4460" in output, output
    assert f"NTP {v4(SERVERS['redirect'])}:123" in output, output
    assert took < 10, f"took {took:.1f} s"


def test_tcp_falls_back_to_ipv4_when_ipv6_gets_no_answer():
    # Connection attempts over IPv6 get no answer.
    blackhole("meta nfproto ipv6 tcp flags syn")
    try:
        code, output, took = host_once()
    finally:
        sh(CONFIG["nft"], "delete table inet blackhole")
    assert_equal(code, 0, f"exit code ({output})")
    assert "DoH dns.google at 8.8.8.8:443" in output, output
    assert f"NTS-KE time.cloudflare.com at {v4(SERVERS['good'])}:4460" in output, output
    assert took < 10, f"took {took:.1f} s"


def test_the_service_steps_a_wrong_clock():
    ssh(f"sed -i 's|command /usr/sbin/router-control$|command /usr/sbin/router-control --ca {ROUTER_CA}|' "
        "/etc/init.d/router-control")
    set_router_clock(time.time() - 25 * 365 * 86400)
    mark = doh_mark()
    since = restart_service()
    stepped = wait_for_log("stepped the clock by +", since, 300)
    assert clock_is_right(), f"the router's clock is {router_clock()}, the host's {time.time():.0f}"
    asking = next(line for line in log_lines()[since:] if "time sync: asking" in line)
    assert "counts as synchronized" not in asking, asking
    # "asking D1 and N1; D2 and N2": no operator twice, each NTS name asked of its set's DoH.
    pairs = [p.split(" and ") for p in asking.split("asking ", 1)[1].split("; ")]
    operators = [OPERATOR[h] for pair in pairs for h in pair]
    assert len(set(operators)) == 4, f"{pairs}: {operators}"
    for doh, nts in pairs:
        providers = {q["provider"] for q in queries(mark) if q["name"] == nts}
        assert_equal(providers, {doh}, f"DoH servers asked for {nts}")
    print(stepped)


def test_the_clock_does_not_count_as_synchronized_after_a_restart():
    # Off by more than the 10 s a synchronized clock may be off: a restarted program has
    # not synchronized, so it steps.
    set_router_clock(time.time() + 40)
    since = restart_service()
    wait_for_log("stepped the clock by -", since, 300)
    assert clock_is_right(), f"the router's clock is {router_clock()}, the host's {time.time():.0f}"


def test_a_failed_run_is_retried_a_minute_later():
    ssh("nft add table inet blackhole && "
        "nft add chain inet blackhole out '{ type filter hook output priority 0; }' && "
        "nft add rule inet blackhole out tcp dport 443 reject with tcp reset")
    since = restart_service()
    try:
        wait_for_log("time sync failed", since, 180)
        failed = time.monotonic()
    finally:
        ssh("nft delete table inet blackhole")
    count = len([line for line in log_lines()[since:] if "time sync: asking" in line])
    wait_until(lambda: len([line for line in log_lines()[since:] if "time sync: asking" in line]) > count,
               120, 1, "the next run")
    gap = time.monotonic() - failed
    assert 55 <= gap <= 75, f"the next run started {gap:.0f} s after the failure"
    wait_for_log("stepped the clock by", since, 180)


def test_the_program_is_restarted_a_minute_after_it_exits():
    pid = ssh("pidof router-control").strip()
    ssh(f"kill -9 {pid}")
    killed = time.monotonic()
    restarted = wait_until(lambda: (lambda p: p if p and p != pid else None)(run("pidof router-control").stdout.strip()),
                           150, 1, "a new router-control")
    took = time.monotonic() - killed
    assert 55 <= took <= 75, f"restarted after {took:.0f} s (pid {restarted})"


ALL_TESTS = [
    test_boots,
    test_built_in_ntp_is_off,
    test_control_program_is_a_respawning_service,
    test_impersonated_providers_are_not_trusted_without_the_test_ca,
    test_pinned_sets_use_their_own_doh_server_and_post_quantum_tls,
    test_an_expired_nts_certificate_fails_the_run,
    test_an_expired_doh_certificate_fails_the_run,
    test_an_untrusted_doh_certificate_fails_the_run,
    test_tls_1_2_is_refused,
    test_a_doh_server_without_http2_is_refused,
    test_a_refused_doh_stream_is_retried,
    test_an_nts_redirect_is_followed,
    test_offsets_that_disagree_fail_the_run,
    test_a_time_before_the_floor_fails_the_run,
    test_a_set_taking_more_than_a_minute_fails_the_run,
    test_ipv6_is_preferred,
    test_udp_falls_back_to_ipv4_when_ipv6_gets_no_answer,
    test_tcp_falls_back_to_ipv4_when_ipv6_gets_no_answer,
    test_the_service_steps_a_wrong_clock,
    test_the_clock_does_not_count_as_synchronized_after_a_restart,
    test_a_failed_run_is_retried_a_minute_later,
    test_the_program_is_restarted_a_minute_after_it_exits,
]


def selected_tests(names):
    """All tests, or the boot test plus the named ones (for debugging)."""
    if not names:
        return ALL_TESTS
    unknown = set(names) - {t.__name__ for t in ALL_TESTS}
    assert not unknown, f"unknown tests: {sorted(unknown)}"
    return [ALL_TESTS[0], *[t for t in ALL_TESTS[1:] if t.__name__ in names]]


if __name__ == "__main__":
    try:
        run_tests(selected_tests(sys.argv[2:]))
    except SystemExit:
        for name, _ in PROCESSES:
            print(f"--- {name} output (last lines)")
            print("\n".join((WORK / f"{name}.out").read_text().splitlines()[-20:]))
        print("--- DoH log (last lines)")
        print("\n".join(DOH_LOG.read_text().splitlines()[-30:]) if DOH_LOG.exists() else "(none)")
        raise
    finally:
        if "machine" in ROUTER:
            ROUTER["machine"].stop()
        for _, process in PROCESSES:
            process.kill()
