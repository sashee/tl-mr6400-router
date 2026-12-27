"""Time sync and upgrade test: the control program of the QEMU (malta) image against the
impersonated internet (tests/internet): its real, built-in providers and upgrade source,
served in the test's network namespace with certificates of a test CA that the router trusts
only where the test says so (--ca). The router's WAN is QEMU's user network, which carries
the router's TCP and UDP, over IPv4 and IPv6, to sockets in that namespace.

The router's WAN has IPv4 only, like the carrier's. IPv6 (preferred, and the fallback to
IPv4 when IPv6 gets no answer) is tested with the program built for the build machine, run in
the test's namespace: QEMU's user network completes IPv6 TCP handshakes but does not deliver
the guest's TCP data (QEMU 11.1), so the router's own binary cannot be tested over IPv6.

The upgrade's failures are tested here; the QEMU machine has no firmware to upgrade (OpenWrt's
sysupgrade refuses every image on malta). The flash test installs an image with it.

Usage: timesync_test.py CONFIG.json
"""

import gzip
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

CONFIG = json.loads(pathlib.Path(sys.argv[1]).read_text())

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "internet"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "vm"))

from internet import NTS_SERVERS as SERVERS, REDIRECT, Internet, enter_namespace, sh, v4, v6  # noqa: E402

enter_namespace(CONFIG["unshare"])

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
ROUTER_CA = "/tmp/timesync-test-ca.pem"
PINNED = ["dns.google/time.cloudflare.com", "dns10.quad9.net/nts.netnod.se"]

INTERNET = Internet(CONFIG, WORK)
set_state = INTERNET.set_state
doh_events = INTERNET.doh_events
doh_mark = INTERNET.doh_mark
queries = INTERNET.queries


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
    INTERNET.start()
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


# --- the upgrade ----------------------------------------------------------------

UPGRADE = EXPECT["upgrade"]
# The commit the router runs, for the upgrade tests: the image's own has "-dirty" appended
# when it is built from a modified checkout, which no repository names.
RUNNING = "5555555555555555555555555555555555555555"
NEWER = "0123456789abcdef0123456789abcdef01234567"
UPGRADE_IMAGE = "/tmp/control-script-sysupgrade.bin"
REFS_PATH = f"/{UPGRADE['repository']}.git/git-upload-pack"
RELEASE_PATH = f"/{UPGRADE['repository']}/releases/download/build-{NEWER}/{UPGRADE['file']}"
FILES_HOST = CONFIG["githubFilesHost"]


def release_file():
    """A 1 MiB release file (OpenWrt's sysupgrade refuses anything on the QEMU machine)."""
    path = WORK / "release.bin"
    if not path.exists():
        path.write_bytes(bytes(range(256)) * 4096)
    return path


def upgrade_command(ca=True):
    return " ".join(["router-control", *(["--ca", ROUTER_CA] if ca else []), "upgrade"])


def router_upgrade(ca=True):
    """`router-control upgrade` on the router: (exit code, output of it and of sysupgrade)."""
    result = run(upgrade_command(ca))
    output = result.stderr + result.stdout
    print(output, end="")
    return result.returncode, output


def github_requests(since):
    return [(e["host"], e["method"], e["path"]) for e in INTERNET.github_events(since) if e["event"] == "request"]


def image_left_behind():
    return run(f"[ -e {UPGRADE_IMAGE} ] && echo yes || echo no").stdout.strip() == "yes"


def runs_of(events, pause):
    """The DoH connections of `events`, grouped into runs: a run ends where no connection
    started for `pause` seconds. The (first, last) connection time of every run."""
    times = [e["time"] for e in events if e["event"] == "connect"]
    starts = [t for i, t in enumerate(times) if i == 0 or t - times[i - 1] > pause]
    ends = [t for i, t in enumerate(times) if i == len(times) - 1 or times[i + 1] - t > pause]
    return list(zip(starts, ends))


def test_upgrade_needs_a_synchronized_clock():
    # Without the test CA, every time sync fails: it is retried 10 times, 5 s after each
    # failed run, and then the upgrade asks nothing.
    INTERNET.set_github(NEWER, {NEWER: release_file()})
    mark, dns = INTERNET.github_mark(), doh_mark()
    code, output = router_upgrade(ca=False)
    assert code != 0, output
    assert_equal(output.count("time sync failed"), 11, f"failed time syncs ({output})")
    assert "time sync: retry 10 of 10" in output and "retry 11" not in output, output
    assert "upgrade failed: the system clock is not synchronized" in output, output
    assert_equal(github_requests(mark), [], "requests to the repository")
    runs = runs_of(doh_events(dns), 4)
    assert_equal(len(runs), 11, f"runs seen by the DoH servers ({runs})")
    gaps = [later[0] - earlier[1] for earlier, later in zip(runs, runs[1:])]
    assert all(gap >= 4.5 for gap in gaps), f"seconds between runs: {gaps}"


def test_upgrade_goes_on_once_a_retried_time_sync_succeeds():
    # Every DoH server fails until two runs failed; then a retry succeeds.
    set_state(modes={s["host"]: "http1" for s in DOH})
    INTERNET.set_github(RUNNING)
    ssh(f"echo {RUNNING} > /etc/build-info")
    mark = doh_mark()
    upgrade = background(upgrade_command())
    try:
        wait_until(lambda: len(runs_of(doh_events(mark), 4)) >= 2, 120, 0.5, "two failed runs")
        set_state()
        output, _ = upgrade.communicate(timeout=300)
    finally:
        set_state()
        if upgrade.poll() is None:
            ssh("killall router-control || true")
            upgrade.wait(timeout=60)
    print(output, end="")
    assert_equal(upgrade.returncode, 0, f"exit code ({output})")
    assert output.count("does not offer HTTP/2") >= 2, output
    assert "time sync: retry 1 of 10" in output, output
    assert "time sync: stepped the clock by" in output, output
    assert f"upgrade: up to date ({RUNNING})" in output, output


def test_upgrade_does_nothing_when_the_router_runs_the_newest_commit():
    assert_equal(ssh("cat /etc/build-info"), EXPECT["revision"] + "\n", "/etc/build-info")
    ssh(f"echo {RUNNING} > /etc/build-info")
    INTERNET.set_github(RUNNING)
    mark, dns = INTERNET.github_mark(), doh_mark()
    code, output = router_upgrade()
    assert_equal(code, 0, f"exit code ({output})")
    assert "time sync: stepped the clock by" in output, output
    assert f"upgrade: running {RUNNING}, the newest is {RUNNING}" in output, output
    assert f"upgrade: up to date ({RUNNING})" in output, output
    assert_equal(github_requests(mark), [(UPGRADE["host"], "POST", REFS_PATH)], "requests")
    request = next(e for e in INTERNET.github_events(mark) if e["event"] == "request")
    assert_equal(request["headers"].get("git-protocol"), "version=2", "Git-Protocol")
    assert_equal(request["headers"].get("content-type"), "application/x-git-upload-pack-request", "Content-Type")
    ls_refs = next(e for e in INTERNET.github_events(mark) if e["event"] == "ls-refs")
    assert_equal((ls_refs["command"], ls_refs["arguments"]),
                 ("command=ls-refs", [f"ref-prefix refs/heads/{UPGRADE['branch']}"]), "ls-refs request")
    sessions = [e for e in INTERNET.github_events(mark) if e["event"] == "tls"]
    assert sessions and all((e["version"], e["alpn"]) == ("TLSv1.3", "h2") for e in sessions), sessions
    # The repository's name, asked of one DoH server.
    lookups = [q for q in queries(dns) if q["name"] == UPGRADE["host"]]
    assert_equal({q["type"] for q in lookups}, {"A", "AAAA"}, f"lookups of {UPGRADE['host']}")
    assert_equal(len({q["provider"] for q in lookups}), 1, f"DoH servers asked ({lookups})")
    assert not image_left_behind()


def test_upgrade_waits_for_the_release_of_the_newest_commit():
    INTERNET.set_github(NEWER)
    code, output = router_upgrade()
    assert code != 0, output
    assert f"{RELEASE_PATH} answered HTTP 404" in output, output
    assert not image_left_behind()


def test_upgrade_follows_the_redirect_and_leaves_the_decision_to_sysupgrade():
    INTERNET.set_github(NEWER, {NEWER: release_file()})
    # An image a crashed run left behind is deleted.
    ssh(f"echo left behind > {UPGRADE_IMAGE}")
    mark, dns = INTERNET.github_mark(), doh_mark()
    code, output = router_upgrade()
    assert code != 0, output
    assert f"upgrade: saved {release_file().stat().st_size} bytes" in output, output
    assert "Firmware upgrade is not implemented for this platform." in output, output
    assert "upgrade failed: sysupgrade -T refused the image" in output, output
    requests = github_requests(mark)
    assert_equal([r[:2] for r in requests],
                 [(UPGRADE["host"], "POST"), (UPGRADE["host"], "GET"), (FILES_HOST, "GET")], "requests")
    assert_equal(requests[1][2], RELEASE_PATH, "the release's path")
    assert requests[2][2].startswith(f"/build-{NEWER}/{UPGRADE['file']}?token="), requests
    # The redirect is logged without its signed query.
    assert f"redirects (302) to https://{FILES_HOST}/build-{NEWER}/{UPGRADE['file']}" in output, output
    assert "signed-and-secret" not in output, output
    for host in [UPGRADE["host"], FILES_HOST]:
        assert any(q["name"] == host for q in queries(dns)), f"{host} was not resolved with DoH"
    assert not image_left_behind()


def test_upgrade_refuses_a_file_larger_than_8_mib():
    for mode, expected in [("oversize", "the file is larger than 8388608 bytes (9437184 bytes)"),
                           ("oversize-unannounced", "the file is larger than 8388608 bytes")]:
        INTERNET.set_github(NEWER, {NEWER: release_file()}, mode=mode)
        code, output = router_upgrade()
        assert code != 0, output
        assert expected in output, f"{mode}: {output}"
        assert "sysupgrade -T" not in output, output
        assert not image_left_behind(), mode


def test_upgrade_refuses_a_truncated_file():
    INTERNET.set_github(NEWER, {NEWER: release_file()}, mode="truncated")
    code, output = router_upgrade()
    assert code != 0, output
    assert f"cannot read the answer of https://{FILES_HOST}/build-{NEWER}" in output, output
    assert not image_left_behind()


def test_upgrade_checks_the_time_of_certificates():
    INTERNET.set_github(NEWER, {NEWER: release_file()}, mode="expired")
    code, output = router_upgrade()
    assert code != 0, output
    assert f"TLS with {UPGRADE['host']}" in output and "expired" in output, output


def background(command):
    """`command` on the router, over an SSH connection of its own, until killed."""
    return subprocess.Popen([*ROUTER["ssh"].args("-o", "LogLevel=ERROR"), command],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def test_upgrades_do_not_overlap():
    INTERNET.set_github(NEWER, {NEWER: release_file()}, mode="hang-refs")
    mark = INTERNET.github_mark()
    first = background(upgrade_command())
    try:
        wait_until(lambda: any(e["event"] == "ls-refs" for e in INTERNET.github_events(mark)), 120, 1,
                   "the first run's ls-refs")
        code, output = router_upgrade()
    finally:
        ssh("killall router-control || true")
        first.wait(timeout=60)
    assert code != 0, output
    assert "/tmp/control-script-sysupgrade.lock is locked: another run is in progress" in output, output
    # The killed run's lock went with it.
    INTERNET.set_github(RUNNING)
    code, output = router_upgrade()
    assert_equal(code, 0, f"exit code after the other run was killed ({output})")


def test_time_syncs_do_not_overlap():
    set_state(modes={"dns10.quad9.net": "hang"})
    mark = doh_mark()
    arguments = " ".join(f"--set {s}" for s in PINNED)
    first = background(f"router-control --ca {ROUTER_CA} --once --dry-run {arguments}")
    try:
        wait_until(lambda: any(e["event"] == "connect" and e["mode"] == "hang" for e in doh_events(mark)),
                   60, 0.5, "the first run's DoH connection")
        code, output = once()
    finally:
        first.wait(timeout=120)
        set_state()
    assert code != 0, output
    assert "/tmp/control-script-time-sync.lock is locked: another run is in progress" in output, output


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
    test_upgrade_needs_a_synchronized_clock,
    test_upgrade_does_nothing_when_the_router_runs_the_newest_commit,
    test_upgrade_goes_on_once_a_retried_time_sync_succeeds,
    test_upgrade_waits_for_the_release_of_the_newest_commit,
    test_upgrade_follows_the_redirect_and_leaves_the_decision_to_sysupgrade,
    test_upgrade_refuses_a_file_larger_than_8_mib,
    test_upgrade_refuses_a_truncated_file,
    test_upgrade_checks_the_time_of_certificates,
    test_upgrades_do_not_overlap,
    test_time_syncs_do_not_overlap,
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
        INTERNET.report()
        raise
    finally:
        if "machine" in ROUTER:
            ROUTER["machine"].stop()
        INTERNET.stop()
