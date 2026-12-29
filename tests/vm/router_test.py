"""VM tests: the QEMU (malta) build of the router image booted in QEMU.

Network layout of the router VM:
  eth0  LAN   QEMU user network 192.168.1.0/24; the host reaches the router's
              SSH and DNS through it, like a computer on the LAN
  eth1  WAN   QEMU user network 10.0.2.0/24, stands in for the LTE modem
              (it provides an address, a gateway and the "carrier" DNS)
  eth2  LAN   socket link to a second VM acting as a LAN client
Wi-Fi uses two simulated radios (mac80211_hwsim): radio0 is the router's
access point, radio1 acts as a Wi-Fi client.

Usage: router_test.py CONFIG.json
"""

import ipaddress
import json
import os
import pathlib
import shlex
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import gzip
import shutil

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from harness import (  # noqa: E402
    assert_equal,
    named_section,
    parse_uci_export,
    run_tests,
    sections_of_type,
)
from machine import Machine, Ssh, Terminal, free_port, wait_until  # noqa: E402
import mcp  # noqa: E402

CONFIG = json.loads(pathlib.Path(sys.argv[1]).read_text())
EXPECT = CONFIG["expectations"]
BOARD = EXPECT["boards"]["qemu"]
IMAGE_DIR = pathlib.Path(CONFIG["image"])
KERNEL = next(IMAGE_DIR.glob("*-vmlinux.elf"))
ROOTFS = next(IMAGE_DIR.glob("*-rootfs-squashfs.img.gz"))
QEMU = CONFIG["qemu"]
WORK = pathlib.Path(tempfile.mkdtemp())

KEY = WORK / "id_ed25519"
shutil.copy(CONFIG["testKey"], KEY)
KEY.chmod(0o600)
TEST_PUBLIC_KEY = pathlib.Path(CONFIG["testPublicKey"]).read_text().strip()

PORTS = {name: free_port() for name in ["lan_ssh", "lan_dns", "wan_ssh", "wan_dns", "lan2"]}
ROUTER_LAN = "192.168.1.1"
ROUTER_WAN = "10.0.2.15"  # first address of QEMU's user network DHCP
CARRIER_DNS = "10.0.2.3"  # DNS server of QEMU's user network
HOST_FROM_WAN = "10.0.2.2"  # QEMU's user network maps this to the host
PASSWORD = "correct horse battery staple"
STATE = {}


def pristine_disk(name):
    disk = WORK / f"{name}.img"
    with gzip.open(ROOTFS) as src, open(disk, "wb") as dst:
        shutil.copyfileobj(src, dst)
    return disk


def base_args(disk, memory):
    return [
        QEMU, "-M", "malta", "-m", str(memory),
        "-kernel", str(KERNEL), "-append", "root=/dev/sda console=ttyS0",
        "-drive", f"file={disk},format=raw,if=ide",
        "-nic", "none",
    ]


# All network cards are e1000: QEMU's pcnet (malta's default) loses short
# frames such as ARP on the link between two VMs.
def router_args(disk):
    lan = (f"user,id=lan,ipv6=off,net=192.168.1.0/24,host=192.168.1.2,dhcpstart=192.168.1.240,"
           f"hostfwd=tcp:127.0.0.1:{PORTS['lan_ssh']}-{ROUTER_LAN}:22,"
           f"hostfwd=tcp:127.0.0.1:{PORTS['lan_dns']}-{ROUTER_LAN}:53")
    wan = (f"user,id=wan,ipv6=off,"
           f"hostfwd=tcp:127.0.0.1:{PORTS['wan_ssh']}-{ROUTER_WAN}:22,"
           f"hostfwd=tcp:127.0.0.1:{PORTS['wan_dns']}-{ROUTER_WAN}:53")
    return [
        *base_args(disk, 256),
        "-netdev", lan, "-device", "e1000,netdev=lan",
        "-netdev", wan, "-device", "e1000,netdev=wan",
        "-netdev", f"socket,id=lan2,listen=127.0.0.1:{PORTS['lan2']}", "-device", "e1000,netdev=lan2",
    ]


def wait_for_boot(ssh):
    """SSH answers before procd has started every service, and a reboot
    requested before then can get lost; wait until the boot has finished."""
    ssh.wait(timeout=900)
    ssh("while ! logread | grep -q 'init complete'; do sleep 1; done", timeout=300)


def boot_router(name):
    machine = Machine(name, router_args(pristine_disk(name)), WORK)
    ssh = Ssh(KEY, PORTS["lan_ssh"])
    wait_for_boot(ssh)
    STATE.update(machine=machine, ssh=ssh)
    return machine, ssh


def reboot():
    """Reboot the router and wait until the boot has finished."""
    machine = STATE["machine"]
    mark = machine.console.position()
    STATE["ssh"].run("reboot", check=False)
    machine.console.wait_for(r"reboot: Restarting system", 120, mark)
    machine.console.wait_for(r"Please press Enter to activate this console", 900, mark)
    wait_for_boot(STATE["ssh"])


def ssh(command, **kwargs):
    return STATE["ssh"](command, **kwargs)


def login():
    """An interactive SSH session: a terminal, as `ssh root@router` gives one."""
    return Terminal(STATE["ssh"])


def export(config):
    return parse_uci_export(ssh(f"uci export {config}"))


def set_wifi_password(password):
    """Run the laptop-side `nix run .#set-wifi-password` against the VM."""
    options = " ".join(Ssh(KEY, PORTS["lan_ssh"]).args()[1:-1])
    return subprocess.run(
        [CONFIG["setWifiPassword"], "root@127.0.0.1"],
        input=password + "\n", capture_output=True, text=True, timeout=120, check=False,
        env={**os.environ, "ROUTER_SSH_OPTIONS": options})


def ssh_debug(port, *options):
    """Run `ssh -v true`; return (returncode, stderr)."""
    result = subprocess.run(
        [*Ssh(KEY, port).args("-v", *options), "true"],
        capture_output=True, text=True, timeout=120, check=False)
    return result.returncode, result.stderr


# --- DNS over TCP (QEMU forwards TCP; with UDP a dropped query is
# indistinguishable from a broken forward) ---------------------------------

def dns_query(name, query_id=0x4242):
    header = struct.pack(">HHHHHH", query_id, 0x0100, 1, 0, 0, 0)
    labels = b"".join(bytes([len(part)]) + part.encode() for part in name.split("."))
    return header + labels + b"\0" + struct.pack(">HH", 1, 1)


def skip_name(message, pos):
    while True:
        length = message[pos]
        if length == 0:
            return pos + 1
        if length & 0xC0 == 0xC0:
            return pos + 2
        pos += length + 1


def a_records(message):
    _, _, questions, answers, _, _ = struct.unpack(">HHHHHH", message[:12])
    pos = 12
    for _ in range(questions):
        pos = skip_name(message, pos) + 4
    addresses = []
    for _ in range(answers):
        pos = skip_name(message, pos)
        rtype, _, _, length = struct.unpack(">HHIH", message[pos:pos + 10])
        pos += 10
        if rtype == 1:
            addresses.append(socket.inet_ntoa(message[pos:pos + 4]))
        pos += length
    return addresses


def recv_exact(sock, size):
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("connection closed")
        data += chunk
    return data


def resolve_over_tcp(port, name):
    """A records for name from the DNS server behind the forwarded port, or
    None if the connection is refused or closed without an answer."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            query = dns_query(name)
            sock.sendall(struct.pack(">H", len(query)) + query)
            length = struct.unpack(">H", recv_exact(sock, 2))[0]
            return a_records(recv_exact(sock, length))
    except (ConnectionError, OSError):
        return None


# --- boot -------------------------------------------------------------------

def test_boots_and_applies_configuration():
    boot_router("router")
    left = ssh("ls /etc/uci-defaults").split()
    script = pathlib.PurePath(EXPECT["scriptPath"]).name
    assert script not in left, f"{script} failed on the first boot"


def test_hostname_and_timezone():
    assert_equal(ssh("uname -n").strip(), EXPECT["hostname"], "hostname")
    assert_equal(ssh("date +%Z").strip(), EXPECT["timezone"], "timezone")


def test_build_info_records_the_commit():
    assert_equal(ssh("cat /etc/build-info"), EXPECT["revision"] + "\n", "/etc/build-info")


# --- SSH --------------------------------------------------------------------

def test_ssh_uses_post_quantum_key_exchange_and_ed25519():
    code, log = ssh_debug(PORTS["lan_ssh"])
    assert_equal(code, 0, "ssh exit code")
    assert "kex: algorithm: mlkem768x25519-sha256" in log, log
    assert "kex: host key algorithm: ssh-ed25519" in log, log
    assert 'Authenticated to 127.0.0.1' in log and 'using "publickey"' in log, log


def test_ssh_sntrup761_key_exchange_works():
    code, log = ssh_debug(PORTS["lan_ssh"], "-o", "KexAlgorithms=sntrup761x25519-sha512")
    assert_equal(code, 0, "ssh exit code")
    assert "kex: algorithm: sntrup761x25519-sha512" in log, log


def test_ssh_password_login_is_disabled():
    code, log = ssh_debug(PORTS["lan_ssh"], "-o", "PubkeyAuthentication=no",
                          "-o", "PreferredAuthentications=password,keyboard-interactive")
    assert code != 0, "login without a key succeeded"
    assert "Permission denied (publickey)" in log, log


def test_ssh_rejects_unknown_key():
    other = WORK / "other_key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(other)], check=True)
    result = Ssh(other, PORTS["lan_ssh"]).run("true", check=False)
    assert result.returncode != 0, "an unknown key was accepted"


def test_ssh_listens_only_on_lan():
    listeners = [line.split()[3] for line in ssh("netstat -ltn").splitlines()
                 if line.startswith("tcp") and line.split()[3].rsplit(":", 1)[1] == str(EXPECT["sshPort"])]
    assert listeners, "dropbear is not listening"
    lan = ipaddress.ip_network("192.168.1.0/24")
    ula = ipaddress.ip_network(ssh("uci get network.globals.ula_prefix").strip())
    for listener in listeners:
        address = ipaddress.ip_address(listener.rsplit(":", 1)[0])
        assert address in lan or address in ula, f"dropbear listens on {listener}"


def test_ssh_not_reachable_from_lte_side():
    result = Ssh(KEY, PORTS["wan_ssh"]).run("true", check=False, timeout=60)
    assert result.returncode != 0, "SSH works from the LTE side"


# --- mcp-register -------------------------------------------------------------

def test_mcp_register_is_on_the_path():
    assert_equal(ssh("command -v mcp-register").strip(), "/usr/bin/mcp-register",
                 "mcp-register on the PATH")


def test_mcp_register_keeps_its_error_messages():
    """Runs before anything forwards a broker socket to the router."""
    result = STATE["ssh"].run("mcp-register --prefix true", check=False)
    assert result.returncode != 0, "mcp-register succeeded without a broker"
    assert "Error: no broker at /tmp/host-tools-mcp/broker.sock" in result.stderr, result.stderr
    result = STATE["ssh"].run("mcp-register --prefix", check=False)
    assert "Error: --prefix needs a command" in result.stderr, result.stderr


def test_mcp_register_works_through_ssh_mcp():
    """What the laptop does: ssh-mcp forwards the broker's socket to the
    router, mcp-register registers a command there as a tool, and the agents'
    MCP server calls it. Both ways of registering, calls with and without a
    terminal."""
    tmpdir = pathlib.Path(tempfile.mkdtemp(dir=WORK))
    log = open(WORK / "ssh-mcp.log", "w")
    server = mcp.McpServer(CONFIG["mcpServer"], tmpdir)
    broker = mcp.start_broker(CONFIG["mcpBroker"], tmpdir)
    ssh_args = Ssh(KEY, PORTS["lan_ssh"]).args()[1:]
    sessions = []
    try:
        # A prefix: the caller appends the arguments.
        sessions.append(mcp.ssh_mcp(CONFIG["sshMcp"], ssh_args, "mcp-register --prefix sh -c",
                                    tmpdir, log))
        prefix_tool = server.wait_for_new_tool(set())
        assert_equal(prefix_tool, "sh_c", "tool registered for `sh -c`")
        check_terminal = "uname -m; [ -t 1 ] && echo terminal || echo no terminal"
        plain = server.call(prefix_tool, args=[check_terminal])
        assert_equal(plain["structuredContent"],
                     {"exitCode": 0, "stdout": "mips\nno terminal", "stderr": ""}, "plain call")
        pty = server.call(prefix_tool, args=[check_terminal], vt=True)
        assert_equal(pty["structuredContent"]["stdout"], "mips\nterminal", "call in a terminal")

        # A fixed command, read from stdin.
        sessions.append(mcp.ssh_mcp(CONFIG["sshMcp"], ssh_args, "mcp-register",
                                    tmpdir, log, stdin="cat /proc/sys/kernel/hostname"))
        fixed_tool = server.wait_for_new_tool({prefix_tool})
        fixed = server.call(fixed_tool)
        assert_equal(fixed["structuredContent"],
                     {"exitCode": 0, "stdout": EXPECT["hostname"], "stderr": ""}, "fixed command")
    except BaseException:
        log.flush()
        print(f"ssh-mcp output:\n{(WORK / 'ssh-mcp.log').read_text()}")
        raise
    finally:
        for session in sessions:
            session.kill()
            session.wait()
        broker.kill()
        broker.wait()
        server.stop()
        log.close()


# --- shell history ------------------------------------------------------------
# Every interactive SSH session has the mcp-register command in the shell
# history: the up arrow brings it. OpenWrt keeps the history in /tmp, so it
# starts empty at every boot.

HISTORY_COMMAND = EXPECT["historyCommand"]


def assert_recalls(*expected):
    """Log in with a terminal and press the up arrow once for each of
    `expected`, newest first: after each press, the command line must be
    that entry. Runs nothing, so the history stays as it was."""
    with login() as terminal:
        for entry in expected:
            terminal.type(Terminal.UP)
            terminal.wait_for_input(entry)


def test_first_login_finds_mcp_register_in_shell_history():
    """The first interactive session since the boot: the history is empty."""
    assert_recalls(HISTORY_COMMAND)


def test_shell_history_gets_mcp_register_only_if_missing():
    """A login leaves the history alone while the command is in it, so the
    last command typed stays the first one the up arrow brings; once the
    command has gone from the history, the next login adds it again."""
    with login() as terminal:
        terminal.run("uname -n")
    assert_recalls("uname -n", HISTORY_COMMAND)

    # A login shell, for the HISTFILE that /etc/profile sets.
    STATE["ssh"].run("sh -l", stdin=(
        f'grep -vxF -e {shlex.quote(HISTORY_COMMAND)} "$HISTFILE" > /tmp/history.new\n'
        'mv /tmp/history.new "$HISTFILE"\n'))
    assert_recalls(HISTORY_COMMAND, "uname -n")


# --- service sandboxes --------------------------------------------------------

# The programs the spec requires to run in the sandboxes OpenWrt defines for
# them.
SANDBOXED = ["hostapd", "dnsmasq"]

# Linux capabilities in bit order (include/uapi/linux/capability.h).
CAPABILITIES = [
    "CAP_CHOWN", "CAP_DAC_OVERRIDE", "CAP_DAC_READ_SEARCH", "CAP_FOWNER", "CAP_FSETID",
    "CAP_KILL", "CAP_SETGID", "CAP_SETUID", "CAP_SETPCAP", "CAP_LINUX_IMMUTABLE",
    "CAP_NET_BIND_SERVICE", "CAP_NET_BROADCAST", "CAP_NET_ADMIN", "CAP_NET_RAW",
    "CAP_IPC_LOCK", "CAP_IPC_OWNER", "CAP_SYS_MODULE", "CAP_SYS_RAWIO", "CAP_SYS_CHROOT",
    "CAP_SYS_PTRACE", "CAP_SYS_PACCT", "CAP_SYS_ADMIN", "CAP_SYS_BOOT", "CAP_SYS_NICE",
    "CAP_SYS_RESOURCE", "CAP_SYS_TIME", "CAP_SYS_TTY_CONFIG", "CAP_MKNOD", "CAP_LEASE",
    "CAP_AUDIT_WRITE", "CAP_AUDIT_CONTROL", "CAP_SETFCAP", "CAP_MAC_OVERRIDE",
    "CAP_MAC_ADMIN", "CAP_SYSLOG", "CAP_WAKE_ALARM", "CAP_BLOCK_SUSPEND", "CAP_AUDIT_READ",
    "CAP_PERFMON", "CAP_BPF", "CAP_CHECKPOINT_RESTORE",
]

# /proc/PID/status fields and the capability sets of a procd capabilities
# file they show.
CAPABILITY_SETS = {"CapEff": "effective", "CapPrm": "permitted", "CapBnd": "bounding",
                   "CapAmb": "ambient", "CapInh": "inheritable"}

# What makes ujail give a program its own mount namespace (and with it PID
# and IPC namespaces): something to put into its filesystem view.
FILESYSTEM_VIEW = ["procfs", "sysfs", "ubus", "log", "ronly"]


def capability_mask(names):
    return sum(1 << CAPABILITIES.index(name) for name in names)


def process_status(pid):
    """/proc/PID/status of the router's process PID as {field: value}."""
    lines = ssh(f"cat /proc/{pid}/status").splitlines()
    return {key: value.strip() for key, value in (line.split(":", 1) for line in lines)}


def namespaces(pid):
    names = ["mnt", "pid", "ipc", "uts"]
    links = ssh("; ".join(f"readlink /proc/{pid}/ns/{name}" for name in names)).split()
    return dict(zip(names, links))


def children(pid):
    found = ssh(f"grep -l '^PPid:[[:space:]]*{pid}$' /proc/[0-9]*/status 2>/dev/null || true")
    return [path.split("/")[2] for path in found.split()]


def sandboxed_instances():
    """{"service/instance": definition} of the running service instances
    procd runs in a sandbox. Only listed with a sandbox when ujail exists."""
    services = json.loads(ssh("ubus call service list '{\"verbose\": true}'"))
    return {f"{service}/{name}": instance
            for service, definition in services.items()
            for name, instance in definition.get("instances", {}).items()
            if instance.get("running") and "jail" in instance}


def account_ids(path):
    """{name: id} from the router's /etc/passwd or /etc/group."""
    return {fields[0]: fields[2]
            for fields in (line.split(":") for line in ssh(f"cat {path}").splitlines())
            if len(fields) > 2}


def check_sandbox(what, instance, accounts, init_namespaces):
    """The program runs as instance's sandbox definition says; its name."""
    assert_equal(ssh(f"readlink /proc/{instance['pid']}/exe").strip(), "/sbin/ujail",
                 f"{what}: program procd starts")
    programs = children(instance["pid"])
    assert len(programs) == 1, f"{what}: ujail runs {programs}, expected one program"
    status = process_status(programs[0])
    for field, account in [("Uid", "user"), ("Gid", "group")]:
        if account in instance:
            assert_equal(status[field].split(), [accounts[account][instance[account]]] * 4,
                         f"{what}: {field} (real, effective, saved, filesystem)")
    if "capabilities" in instance:
        allowed = json.loads(ssh(f"cat {instance['capabilities']}"))
        for field, capability_set in CAPABILITY_SETS.items():
            assert_equal(int(status[field], 16), capability_mask(allowed[capability_set]),
                         f"{what}: {field}")
    if instance.get("no_new_privs"):
        assert_equal(status["NoNewPrivs"], "1", f"{what}: NoNewPrivs")
    own_view = bool(instance.get("mount")) or any(instance["jail"].get(k) for k in FILESYSTEM_VIEW)
    program_namespaces = namespaces(programs[0])
    for name in ["mnt", "pid", "ipc"]:
        assert_equal(program_namespaces[name] != init_namespaces[name], own_view,
                     f"{what}: own {name} namespace")
    return status["Name"]


def test_services_run_in_their_sandboxes():
    """Every service OpenWrt defines a sandbox for runs in it: under ujail,
    as the user, with exactly the capabilities, without privilege gain and in
    the namespaces its definition asks for."""
    accounts = {"user": account_ids("/etc/passwd"), "group": account_ids("/etc/group")}
    init_namespaces = namespaces(1)
    instances = sandboxed_instances()
    programs = {check_sandbox(what, instance, accounts, init_namespaces): what
                for what, instance in instances.items()}
    print(f"sandboxed: {programs}")
    missing = [program for program in SANDBOXED if program not in programs]
    assert not missing, f"not running in a sandbox: {missing} (sandboxed: {programs})"


def test_built_in_ntp_does_not_run():
    """The control program synchronizes the clock (tests/timesync); the built-in NTP
    client and server are off."""
    assert_equal(named_section(export("system"), "ntp")["options"], EXPECT["ntp"]["options"], "system.ntp")
    assert_equal(ssh("pidof ntpd", check=False).strip(), "", "ntpd processes")
    assert "/usr/sbin/router-control" in ssh("ps w"), "router-control is not running"


# --- DNS and firewall ---------------------------------------------------------

# A name the router's dnsmasq answers itself (from /etc/hosts). Upstream
# lookups cannot be tested: the sandbox has no internet.
LOCAL_NAME = "localhost"


def test_dns_answers_on_lan():
    answer = resolve_over_tcp(PORTS["lan_dns"], LOCAL_NAME)
    assert answer == ["127.0.0.1"], f"{LOCAL_NAME} resolved to {answer}"


def test_dns_uses_carrier_dns_servers():
    resolv = ssh("cat /tmp/resolv.conf.d/resolv.conf.auto")
    assert f"nameserver {CARRIER_DNS}" in resolv, resolv


def test_firewall_blocks_dns_from_lte_side():
    # dnsmasq listens on the WAN address too; only the firewall keeps it out.
    assert f"{ROUTER_WAN}:53 " in ssh("netstat -ltn"), "precondition: dnsmasq on the WAN address"
    answer = resolve_over_tcp(PORTS["wan_dns"], LOCAL_NAME)
    assert answer is None, f"DNS answered from the LTE side: {answer}"
    # Control: with the firewall opened for it, the same query is answered,
    # so the refusal above comes from the firewall, not from the test setup.
    ssh("nft insert rule inet fw4 input_wan tcp dport 53 accept")
    try:
        answer = resolve_over_tcp(PORTS["wan_dns"], LOCAL_NAME)
        assert answer == ["127.0.0.1"], f"no DNS answer from the LTE side with the firewall open: {answer}"
    finally:
        ssh("/etc/init.d/firewall reload")
    answer = resolve_over_tcp(PORTS["wan_dns"], LOCAL_NAME)
    assert answer is None, f"DNS still answered from the LTE side after the firewall reload: {answer}"


def test_firewall_configuration():
    assert_equal(export("firewall"), EXPECT["firewall"], "firewall configuration")


def test_firewall_rules_loaded():
    chain = ssh("nft list chain inet fw4 input_wan")
    expected = [r["options"]["name"] for r in sections_of_type(EXPECT["firewall"], "rule")
                if r["options"].get("dest") is None]
    for name in expected:
        assert name in chain, f"rule {name} missing:\n{chain}"
    for name in ["Allow-Ping", "Allow-DHCP-Renew", "Allow-IGMP"]:
        assert name not in chain, f"rule {name} present:\n{chain}"
    assert "reject_from_wan" in chain, chain


# --- LAN client -----------------------------------------------------------------

CLIENT_SETUP = """\
for s in dnsmasq odhcpd firewall dropbear; do /etc/init.d/$s stop; /etc/init.d/$s disable; done
uci set network.lan.proto=dhcp
uci -q delete network.lan.ipaddr; uci -q delete network.lan.netmask; uci -q delete network.lan.ip6assign
uci set network.lan6=interface
uci set network.lan6.proto=dhcpv6
uci set network.lan6.device=@lan
uci commit network
/etc/init.d/network restart
"""


class OneShotServer:
    """Accepts one TCP connection on the host, records the first line it
    receives and closes the connection (BusyBox nc has no timeout option and
    waits for the server to close)."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.received = b""
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        conn, _ = self.sock.accept()
        with conn:
            while b"\n" not in self.received and (chunk := conn.recv(1024)):
                self.received += chunk


def test_lan_client_gets_address_dns_ipv6_and_internet():
    # QEMU's user network on eth0 runs a DHCP server too. OpenWrt's dnsmasq
    # sees it at boot and correctly refuses to serve DHCP. Hide it from the
    # router and the LAN, then restart dnsmasq (test setup only, not part of
    # the image).
    ssh("nft add table bridge vmtest && "
        "nft add chain bridge vmtest forward '{ type filter hook forward priority 0; }' && "
        "nft add chain bridge vmtest input '{ type filter hook input priority 0; }' && "
        "nft add rule bridge vmtest forward iifname eth0 udp sport 67 drop && "
        "nft add rule bridge vmtest input iifname eth0 udp sport 67 drop && "
        "/etc/init.d/dnsmasq restart")
    wait_until(lambda: "DHCP, IP range" in ssh("logread | tail -n 40"), 60, 2, "dnsmasq serving DHCP")

    client = Machine("client", [
        *base_args(pristine_disk("client"), 128),
        "-netdev", f"socket,id=c0,connect=127.0.0.1:{PORTS['lan2']}",
        "-device", "e1000,netdev=c0,id=n0,mac=52:54:00:00:0c:01",
        "-S",
    ], WORK)
    try:
        # The client boots the same image (192.168.1.1, DHCP server); keep it
        # off the wire until it is reconfigured as a plain DHCP client.
        client.hmp("set_link n0 off")
        client.hmp("cont")
        client.activate_shell(timeout=900)
        client.shell(CLIENT_SETUP, timeout=120)
        client.hmp("set_link n0 on")

        def ifstatus(interface, path):
            return client.shell(f"ifstatus {interface} 2>/dev/null | jsonfilter -e '{path}' 2>/dev/null",
                                check=False).strip()

        def lease():
            value = ifstatus("lan", '@["ipv4-address"][0].address')
            try:
                return str(ipaddress.IPv4Address(value))
            except ValueError:
                return None

        address = wait_until(lease, 180, 3, "a DHCPv4 lease on the client")
        assert ipaddress.ip_address(address) in ipaddress.ip_network("192.168.1.0/24"), address
        assert 100 <= int(address.rsplit(".", 1)[1]) < 250, f"{address} is not from the router's pool"
        assert_equal(ifstatus("lan", '@["dns-server"][0]'), ROUTER_LAN, "DNS server from DHCP")
        assert f"via {ROUTER_LAN}" in client.shell("ip route show default"), "default route"

        lookup = client.shell(f"nslookup {LOCAL_NAME} {ROUTER_LAN}")
        assert "127.0.0.1" in lookup, f"the router's DNS did not answer:\n{lookup}"

        ula = ipaddress.ip_network(ssh("uci get network.globals.ula_prefix").strip())

        def client_ipv6():
            for line in client.shell("ip -6 addr show dev br-lan scope global", check=False).splitlines():
                parts = line.split()
                if parts and parts[0] == "inet6":
                    address = ipaddress.ip_interface(parts[1]).ip
                    if address in ula:
                        return str(address)
            return None

        wait_until(client_ipv6, 180, 3, "an IPv6 address from the router's prefix")
        router_ipv6 = str(ula.network_address + 1)
        client.shell(f"ping -c 1 -W 5 {ROUTER_LAN}")
        # The address (DHCPv6) can come before the route to its prefix (the router's
        # advertisement).
        wait_until(lambda: " 0% packet loss" in client.shell(f"ping6 -c 1 -W 5 {router_ipv6}", check=False),
                   60, 3, "the router over IPv6")

        # LAN -> LTE forwarding with NAT: reach a server on the host through the
        # router's WAN side.
        server = OneShotServer()
        client.shell(f"echo hello-from-lan | nc {HOST_FROM_WAN} {server.port}", timeout=60)
        wait_until(lambda: b"hello-from-lan" in server.received, 30, 1, "data from the LAN client")
    finally:
        client.stop()


# --- Wi-Fi ----------------------------------------------------------------------

def access_point_up():
    return "type AP" in ssh("iw dev")


STATION = "phy1-sta0"


def station_status():
    output = ssh(f"wpa_cli -p /var/run/wpa_supplicant -i {STATION} status 2>/dev/null", check=False)
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def connect_station(encryption, key, timeout=90):
    """Configure radio1 as a Wi-Fi client of the router's access point;
    return its wpa_cli status once connected, None on timeout."""
    # Remove the previous client first, so its connection is not mistaken
    # for the new one.
    ssh("uci -q delete wireless.sta; uci commit wireless; wifi reload")
    wait_until(lambda: STATION not in ssh("iw dev"), 60, 2, "the old Wi-Fi client to go away")

    q = shlex.quote
    ssh("uci set wireless.sta=wifi-iface; uci set wireless.sta.device=radio1; "
        "uci set wireless.sta.mode=sta; "
        f"uci set wireless.sta.ssid={q(EXPECT['wifi']['ssid'])}; "
        f"uci set wireless.sta.encryption={q(encryption)}; "
        f"uci set wireless.sta.key={q(key)}; "
        "uci commit wireless; wifi reload")

    def connected():
        status = station_status()
        return status if status.get("wpa_state") == "COMPLETED" else None

    try:
        return wait_until(connected, timeout, 3, f"Wi-Fi client ({encryption})")
    except TimeoutError:
        return None


def test_wifi_is_off_without_password():
    assert_equal(ssh("uci get wireless.ap.disabled").strip(), "1", "wireless.ap.disabled")
    assert not access_point_up(), "an access point runs without a password"


def test_wifi_password_rejects_short_password():
    result = set_wifi_password("short")
    assert result.returncode != 0, "a 5 character password was accepted"
    assert "8 to 63 characters" in result.stderr, result.stderr
    assert_equal(ssh("uci get wireless.ap.disabled").strip(), "1", "wireless.ap.disabled")


def test_wifi_access_point_after_setting_password():
    result = set_wifi_password(PASSWORD)
    assert_equal(result.returncode, 0, f"set-wifi-password exit code ({result.stderr})")
    wait_until(access_point_up, 120, 3, "the access point")
    assert f"country {EXPECT['wifi']['country']}" in ssh("iw reg get"), ssh("iw reg get")
    ap = named_section(export("wireless"), "ap")["options"]
    assert_equal(ap.get("ssid"), EXPECT["wifi"]["ssid"], "SSID")
    assert_equal(ap.get("encryption"), EXPECT["wifi"]["encryption"], "encryption")
    # The pinned interface name is the one the access point runs on.
    ifname = EXPECT["wifi"]["ifname"]
    info = ssh(f"iw dev {shlex.quote(ifname)} info", check=False)
    assert "type AP" in info, f"{ifname} is not the access point: {info!r}"


def test_wifi_client_connects_with_wpa3():
    status = connect_station("sae", PASSWORD)
    assert status is not None, "WPA3 client did not connect"
    assert_equal(status.get("key_mgmt"), "SAE", "key management")
    assert_equal(status.get("ssid"), EXPECT["wifi"]["ssid"], "SSID")


def test_wifi_client_connects_with_wpa2():
    status = connect_station("psk2", PASSWORD)
    assert status is not None, "WPA2 client did not connect"
    assert_equal(status.get("key_mgmt"), "WPA2-PSK", "key management")


def test_wifi_client_with_wrong_password_is_rejected():
    status = connect_station("sae", "not the right password", timeout=45)
    assert status is None, f"connected with a wrong password: {status}"


# --- upgrade keeping the settings ---------------------------------------------

DRIFT = """\
set -e
uci set system.@system[0].hostname=drifted
uci set network.wan.proto=static
uci set dropbear.main.PasswordAuth=on
uci add firewall rule > /dev/null
uci set firewall.@rule[-1].name=Stale-Rule
uci set firewall.@rule[-1].src=wan
uci set firewall.@rule[-1].target=ACCEPT
uci set wireless.stale=wifi-iface
uci set wireless.stale.device=radio0
uci set wireless.stale.mode=ap
uci commit
echo 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDriftDriftDriftDriftDriftDriftDriftDriftDrift stale' >> /etc/dropbear/authorized_keys
"""

# What the first boot after `sysupgrade` does: the kept configuration is
# restored (preinit), then all uci-defaults scripts of the new image run
# (etc/init.d/boot). malta has no sysupgrade support, so both steps are done
# by hand on a freshly flashed machine, using OpenWrt's own code.
APPLY_UPGRADE = """\
set -e
sysupgrade -r /tmp/backup.tgz
rm -rf /etc/uci-defaults && mkdir /etc/uci-defaults && cp /rom/etc/uci-defaults/* /etc/uci-defaults/
eval "$(sed -n '/^uci_apply_defaults() {/,/^}/p' /etc/init.d/boot)"
set +e
uci_apply_defaults
"""


def host_keys():
    return ssh("sha256sum /etc/dropbear/dropbear_*_host_key")


def test_upgrade_keeps_wifi_password_and_restores_settings():
    keys_before = host_keys()
    ssh(DRIFT)
    backup = STATE["ssh"].run("sysupgrade -b /tmp/backup.tgz >/dev/null && cat /tmp/backup.tgz",
                              stdin=b"").stdout
    STATE["machine"].stop()

    _, upgraded = boot_router("upgraded")
    upgraded.run("cat > /tmp/backup.tgz", stdin=backup)
    upgraded(APPLY_UPGRADE)
    reboot()

    assert_equal(ssh("uname -n").strip(), EXPECT["hostname"], "hostname")
    # Otherwise SSH clients would refuse the router after every upgrade.
    assert_equal(host_keys(), keys_before, "SSH host keys")
    assert_equal(export("firewall"), EXPECT["firewall"], "firewall configuration")
    assert_equal(export("dropbear"), EXPECT["dropbear"], "dropbear configuration")
    assert_equal(ssh("cat /etc/dropbear/authorized_keys").splitlines(),
                 EXPECT["authorizedKeys"] + [TEST_PUBLIC_KEY], "authorized_keys")
    assert_equal(named_section(export("network"), "wan")["options"], BOARD["wan"], "network.wan")

    wireless = export("wireless")
    assert_equal([s["name"] for s in sections_of_type(wireless, "wifi-iface")], ["ap"], "wifi-ifaces")
    ap = named_section(wireless, "ap")["options"]
    assert_equal(ap.get("key"), PASSWORD, "Wi-Fi password")
    assert_equal(ap.get("disabled"), "0", "wireless.ap.disabled")
    wait_until(access_point_up, 120, 3, "the access point after the upgrade")


def test_shell_history_gets_mcp_register_after_reboot():
    """The reboot empties the history: had it kept the command typed
    before, that would be the first one the up arrow brings. Last: it
    reboots the router."""
    with login() as terminal:
        terminal.run("uname -n")
    reboot()
    assert_recalls(HISTORY_COMMAND)


ALL_TESTS = [
    test_boots_and_applies_configuration,
    test_hostname_and_timezone,
    test_build_info_records_the_commit,
    test_ssh_uses_post_quantum_key_exchange_and_ed25519,
    test_ssh_sntrup761_key_exchange_works,
    test_ssh_password_login_is_disabled,
    test_ssh_rejects_unknown_key,
    test_ssh_listens_only_on_lan,
    test_ssh_not_reachable_from_lte_side,
    test_mcp_register_is_on_the_path,
    test_mcp_register_keeps_its_error_messages,
    test_mcp_register_works_through_ssh_mcp,
    test_first_login_finds_mcp_register_in_shell_history,
    test_shell_history_gets_mcp_register_only_if_missing,
    test_services_run_in_their_sandboxes,
    test_built_in_ntp_does_not_run,
    test_dns_answers_on_lan,
    test_dns_uses_carrier_dns_servers,
    test_firewall_blocks_dns_from_lte_side,
    test_firewall_configuration,
    test_firewall_rules_loaded,
    test_wifi_is_off_without_password,
    test_lan_client_gets_address_dns_ipv6_and_internet,
    test_wifi_password_rejects_short_password,
    test_wifi_access_point_after_setting_password,
    test_wifi_client_connects_with_wpa3,
    test_wifi_client_connects_with_wpa2,
    test_wifi_client_with_wrong_password_is_rejected,
    test_upgrade_keeps_wifi_password_and_restores_settings,
    test_shell_history_gets_mcp_register_after_reboot,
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
    finally:
        if "machine" in STATE:
            STATE["machine"].stop()
