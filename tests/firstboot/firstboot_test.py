"""Emulated first boot of the real router image.

The root filesystem of the TL-MR6400 image is unpacked and OpenWrt's own
first boot steps run in it under proot + qemu-mipsel: board detection from
the device tree appended to the image's kernel (as /proc/device-tree),
config_generate and all uci-defaults scripts. The resulting configuration
is compared with the spec. A second scenario does the same after restoring
a configuration backup created by the image's own `sysupgrade -b`, which is
what a configuration-keeping upgrade does.

Only `wifi config` is replaced: it needs the radio hardware, so the section
it would generate for the MT7628 radio is written directly.

Usage: firstboot_test.py CONFIG.json
"""

import json
import pathlib
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "lib"))

from harness import (  # noqa: E402
    assert_equal,
    assert_options,
    named_section,
    parse_uci_export,
    run_tests,
    sections_of_type,
)
import firmware  # noqa: E402
from rootfs import extract_rootfs  # noqa: E402

CONFIG = json.loads(pathlib.Path(sys.argv[1]).read_text())
EXPECT = CONFIG["expectations"]
BOARD = EXPECT["boards"]["tl-mr6400-v5"]
IMAGE = next(pathlib.Path(CONFIG["image"]).glob("*-squashfs-sysupgrade.bin"))
WORK = pathlib.Path(tempfile.mkdtemp())

# The properties of the image's device tree that board detection reads
# (/proc/device-tree/compatible and model), as the kernel shows them.
DEVICE_TREE = WORK / "device-tree"
DEVICE_TREE.mkdir()
for prop in ["compatible", "model"]:
    (DEVICE_TREE / prop).write_bytes(firmware.kernel(IMAGE.read_bytes()).device_tree.props[prop])

# What `wifi config` generates for the MT7628 radio (lib/wifi/mac80211.uc).
WIRELESS_DEFAULTS = """\
config wifi-device 'radio0'
	option type 'mac80211'
	option path 'platform/10300000.wmac'
	option band '2g'
	option channel 'auto'
	option htmode 'HT20'
	option country ''
	option num_global_macaddr ''

config wifi-iface 'default_radio0'
	option device 'radio0'
	option network 'lan'
	option mode 'ap'
	option ssid 'OpenWrt'
	option encryption 'none'
	option key ''
	option disabled '1'
"""

# preinit (config restore, config_generate) and boot (uci_apply_defaults)
# of base-files, using the image's own scripts wherever possible.
FIRST_BOOT = """\
set -e
mkdir -p /tmp/.uci /var/lock /var/run /var/state /tmp/resolv.conf.d

# lib/preinit/02_sysinfo: board name and model from the device tree
if [ ! -e /tmp/sysinfo/board_name ]; then
  eval "$(sed -n '/^do_sysinfo_generic() {/,/^}/p' /lib/preinit/02_sysinfo)"
  do_sysinfo_generic
fi

# lib/preinit/80_mount_root: restore a kept configuration
if [ -f /sysupgrade.tgz ]; then
  cd / && tar xzf /sysupgrade.tgz && rm /sysupgrade.tgz
fi

# lib/preinit/82_config_generate
if [ ! -f /etc/board.json ]; then
  /bin/board_detect /tmp/board.json
  mv /tmp/board.json /etc/board.json
  /bin/config_generate > /dev/null
fi

# etc/init.d/boot: wifi config (needs the radio, emulated)
[ -s /etc/config/wireless ] || cat /wireless-defaults > /etc/config/wireless

# etc/init.d/boot: uci_apply_defaults, taken from the image. boot() does
# not use `set -e`, and the scripts must not inherit it.
eval "$(sed -n '/^uci_apply_defaults() {/,/^}/p' /etc/init.d/boot)"
set +e
uci_apply_defaults
"""


def fresh_rootfs(name):
    root = extract_rootfs(IMAGE, WORK / name, CONFIG["unsquashfs"])
    (root / "wireless-defaults").write_text(WIRELESS_DEFAULTS)
    return root


def sh(root, script, stdin=None, binds=()):
    """Run a shell script inside the router's root filesystem. binds: extra
    "host:guest" paths."""
    result = subprocess.run(
        [
            CONFIG["proot"], "-q", CONFIG["qemu"], "-r", str(root), "-w", "/",
            "-b", "/nix", "-b", "/proc", "-b", "/dev", "-b", f"{DEVICE_TREE}:/proc/device-tree",
            *(arg for bind in binds for arg in ("-b", bind)),
            "/bin/sh", "-c", "export PATH=/usr/sbin:/usr/bin:/sbin:/bin; " + script,
        ],
        input=stdin, capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"script failed ({result.returncode}):\n{script}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}")
    return result.stdout


def export(root, config):
    return parse_uci_export(sh(root, f"uci export {config}"))


def first_boot(root):
    print(sh(root, FIRST_BOOT), end="")
    left = sorted(p.name for p in (root / "etc/uci-defaults").iterdir())
    print(f"uci-defaults scripts that did not succeed (kept for the next boot): {left}")
    script = pathlib.PurePath(EXPECT["scriptPath"]).name
    assert script not in left, f"{script} failed, see the output above"


# --- shared assertions -----------------------------------------------------

def check_system(root):
    sections = export(root, "system")
    system = sections_of_type(sections, "system")
    assert_equal(len(system), 1, "number of system sections")
    assert_options(system[0], {
        "hostname": EXPECT["hostname"],
        "timezone": EXPECT["timezone"],
        "zonename": EXPECT["timezone"],
    }, "system")
    # The built-in NTP is off: the control program synchronizes the clock.
    assert_equal(named_section(sections, "ntp"), EXPECT["ntp"], "system.ntp")
    # The board's LAN and WAN LEDs as OpenWrt generates them, and the image's own.
    leds = sections_of_type(sections, "led")
    assert_equal(sorted(s["name"] for s in leds),
                 sorted(["led_lan", "led_wan"] + [s["name"] for s in BOARD["leds"]]),
                 "LED sections")
    for led in BOARD["leds"]:
        assert_equal(named_section(sections, led["name"]), led, f"system.{led['name']}")


def check_network(root):
    network = export(root, "network")
    vlans = sections_of_type(network, "switch_vlan")
    assert_equal([(v["options"]["vlan"], v["options"]["ports"]) for v in vlans],
                 [("1", "0 1 2 3 6t")], "switch VLANs (all four jacks on the LAN)")
    assert_options(named_section(network, "lan"), {
        "proto": "static", "ipaddr": "192.168.1.1", "netmask": "255.255.255.0",
    }, "network.lan")
    wan = named_section(network, "wan")
    assert_equal(wan["options"], BOARD["wan"], "network.wan (LTE)")
    assert not [s for s in network if s["name"] == "wan6"], "network.wan6 must not exist"


def check_firewall(root):
    assert_equal(export(root, "firewall"), EXPECT["firewall"], "firewall configuration")


def check_dropbear(root):
    assert_equal(export(root, "dropbear"), EXPECT["dropbear"], "dropbear configuration")
    keys = (root / "etc/dropbear/authorized_keys").read_text().splitlines()
    assert_equal(keys, EXPECT["authorizedKeys"], "authorized_keys")


def check_wireless(root, key):
    wireless = export(root, "wireless")
    radio = named_section(wireless, "radio0")
    assert_options(radio, {"country": EXPECT["wifi"]["country"], "band": "2g"}, "radio0")
    assert "disabled" not in radio["options"], "radio0 must not be disabled"
    ifaces = sections_of_type(wireless, "wifi-iface")
    assert_equal([i["name"] for i in ifaces], ["ap"], "wifi-iface sections")
    expected = {
        "device": "radio0", "network": "lan", "mode": "ap",
        "ssid": EXPECT["wifi"]["ssid"], "encryption": EXPECT["wifi"]["encryption"],
        "ifname": EXPECT["wifi"]["ifname"], "disabled": "0" if key else "1",
    }
    if key:
        expected["key"] = key
    assert_equal(ifaces[0]["options"], expected, "wireless.ap")


# --- scenario 1: first boot after flashing ---------------------------------

FIRST = {}


def test_first_boot_succeeds():
    FIRST["root"] = fresh_rootfs("first")
    first_boot(FIRST["root"])


def test_board_detection_finds_the_router():
    """The board name and model the image's own detection reads from its
    kernel's device tree: what board-specific defaults and the upgrade
    check go by."""
    sysinfo = FIRST["root"] / "tmp/sysinfo"
    hardware = EXPECT["hardware"]["board"]
    assert_equal((sysinfo / "board_name").read_text().strip(), hardware["compatible"], "board name")
    assert_equal((sysinfo / "model").read_text().strip(), hardware["model"], "model")


def test_first_boot_system():
    check_system(FIRST["root"])


def test_first_boot_network_and_lte():
    check_network(FIRST["root"])


def test_first_boot_firewall():
    check_firewall(FIRST["root"])


def test_first_boot_ssh():
    check_dropbear(FIRST["root"])


def test_first_boot_wifi_is_off_without_password():
    check_wireless(FIRST["root"], key=None)


def test_second_boot_keeps_configuration():
    """uci-defaults scripts that failed run again on the next boot; none of
    them may undo the configuration."""
    root = FIRST["root"]
    first_boot(root)
    check_system(root)
    check_network(root)
    check_firewall(root)
    check_dropbear(root)
    check_wireless(root, key=None)


# The router's LEDs (its device tree) as files: what the image's LED script
# reads and writes. A trigger's own settings exist once it is chosen; the
# netdev ones are there from the start, which the script checks for.
LEDS = ["white:power", "white:lan", "white:wan", "white:wlan",
        "white:signal1", "white:signal2", "white:signal3"]
TRIGGERS = "[none] timer heartbeat default-on netdev switch0 phy0radio phy0tpt"


def test_led_script_sets_up_the_wifi_led():
    """/etc/init.d/led at boot: the Wi-Fi LED follows the access point's
    interface (on while it is up, no blinking), and the signal LEDs are left
    to the control program."""
    leds = WORK / "leds"
    for led in LEDS:
        (leds / led).mkdir(parents=True)
        for name, value in [("trigger", TRIGGERS), ("brightness", "0"), ("max_brightness", "1"),
                            ("device_name", ""), ("link", "0"), ("tx", "0"), ("rx", "0")]:
            (leds / led / name).write_text(value + "\n")
    sh(FIRST["root"], "/etc/init.d/led start", binds=[f"{leds}:/sys/class/leds"])

    def read(led, name):
        return (leds / led / name).read_text().strip()

    wlan = {name: read("white:wlan", name) for name in ["trigger", "device_name", "link", "tx", "rx"]}
    assert_equal(wlan, {"trigger": "netdev", "device_name": EXPECT["wifi"]["ifname"],
                        "link": "1", "tx": "0", "rx": "0"}, "white:wlan")
    for led in ["white:signal1", "white:signal2", "white:signal3"]:
        assert_equal(read(led, "trigger"), TRIGGERS, f"{led} trigger")


def test_router_accepts_the_image_for_upgrade():
    """What `nix run .#deploy` runs on the router before upgrading: the
    image's own `sysupgrade -T` (board and compatibility in the image
    metadata), on the system the image set up."""
    root = FIRST["root"]
    shutil.copy(IMAGE, root / "tmp/upgrade.bin")
    try:
        sh(root, "sysupgrade -T /tmp/upgrade.bin")
        # Control: the same check refuses the image on another board.
        verdict = sh(root, """
            board=$(cat /tmp/sysinfo/board_name)
            echo tplink,tl-mr6400-v4 > /tmp/sysinfo/board_name
            if sysupgrade -T /tmp/upgrade.bin >/dev/null 2>&1; then echo accepted; else echo refused; fi
            echo "$board" > /tmp/sysinfo/board_name
        """)
        assert_equal(verdict.strip(), "refused", "sysupgrade -T on another board")
    finally:
        (root / "tmp/upgrade.bin").unlink()


# --- scenario 2: upgrade keeping the configuration --------------------------

PASSWORD = "correct horse battery staple"
UPGRADED = {}

# Settings changed by hand on the running router before the upgrade; the
# upgrade must undo all of them except the Wi-Fi password.
DRIFT = """\
set -e
uci set system.@system[0].hostname=drifted
uci set network.wan.apn=other
uci set dropbear.main.PasswordAuth=on
uci add firewall rule > /dev/null
uci set firewall.@rule[-1].name=Stale-Rule
uci set firewall.@rule[-1].src=wan
uci set firewall.@rule[-1].target=ACCEPT
uci set wireless.stale=wifi-iface
uci set wireless.stale.device=radio0
uci set wireless.stale.mode=ap
uci set system.led_wlan.trigger=phy0tpt
uci commit
echo 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDriftDriftDriftDriftDriftDriftDriftDriftDrift stale' >> /etc/dropbear/authorized_keys
echo 0000000000000000000000000000000000000000 > /etc/build-info
"""


def test_control_program_starts_on_the_router():
    """The control program's loader and libraries are the image's: it starts, and its
    messages are there."""
    usage = sh(FIRST["root"], "router-control --help")
    assert usage.startswith("usage: router-control"), usage
    refused = sh(FIRST["root"], "router-control --dry-run 2>&1; echo \"exit $?\"")
    assert "--dry-run and --set need --once" in refused and refused.endswith("exit 1\n"), refused


def test_wifi_password_helper_enables_access_point():
    root = FIRST["root"]
    # `wifi reload` needs the running system; stub it out.
    sh(root, "mkdir -p /tmp/stub && printf '#!/bin/sh\\n' > /tmp/stub/wifi && chmod +x /tmp/stub/wifi")
    sh(root, "PATH=/tmp/stub:$PATH wifi-password", stdin=PASSWORD + "\n")
    check_wireless(root, key=PASSWORD)


def test_wifi_password_helper_rejects_short_password():
    root = FIRST["root"]
    try:
        sh(root, "PATH=/tmp/stub:$PATH wifi-password", stdin="short\n")
    except AssertionError:
        pass
    else:
        raise AssertionError("a 5 character password was accepted")
    check_wireless(root, key=PASSWORD)


def test_upgrade_keeping_settings_succeeds():
    old = FIRST["root"]
    sh(old, DRIFT)
    sh(old, "sysupgrade -b /tmp/backup.tgz")
    new = fresh_rootfs("upgraded")
    shutil.copy(old / "tmp/backup.tgz", new / "sysupgrade.tgz")
    first_boot(new)
    UPGRADED["root"] = new


def test_upgrade_keeps_wifi_password():
    check_wireless(UPGRADED["root"], key=PASSWORD)


def test_upgrade_restores_system():
    check_system(UPGRADED["root"])


def test_upgrade_restores_network_and_lte():
    check_network(UPGRADED["root"])


def test_upgrade_restores_firewall():
    check_firewall(UPGRADED["root"])


def test_upgrade_restores_ssh():
    check_dropbear(UPGRADED["root"])


def test_upgrade_records_the_new_image_commit():
    """/etc/build-info is the new image's, not carried over from the old
    system (where DRIFT changed it)."""
    assert_equal((UPGRADED["root"] / "etc/build-info").read_text(), EXPECT["revision"] + "\n",
                 "/etc/build-info after the upgrade")


if __name__ == "__main__":
    run_tests([
        test_first_boot_succeeds,
        test_board_detection_finds_the_router,
        test_first_boot_system,
        test_first_boot_network_and_lte,
        test_first_boot_firewall,
        test_first_boot_ssh,
        test_first_boot_wifi_is_off_without_password,
        test_second_boot_keeps_configuration,
        test_router_accepts_the_image_for_upgrade,
        test_led_script_sets_up_the_wifi_led,
        test_control_program_starts_on_the_router,
        test_wifi_password_helper_enables_access_point,
        test_wifi_password_helper_rejects_short_password,
        test_upgrade_keeping_settings_succeeds,
        test_upgrade_keeps_wifi_password,
        test_upgrade_restores_system,
        test_upgrade_restores_network_and_lte,
        test_upgrade_restores_firewall,
        test_upgrade_restores_ssh,
        test_upgrade_records_the_new_image_commit,
    ])
