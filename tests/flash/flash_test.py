"""The router image booted from a simulated copy of the router's flash.

QEMU has no machine with the router's chip (MT7628), so the router's
kernel cannot run. The QEMU machine's (malta) kernel boots instead, built
with the flash code of the router's kernel (the parity check compares
them), from a disk that stands in for the router's 8 MiB flash chip:
block2mtd turns the disk into a flash device named like the router's, the
kernel command line partitions it the way the router's device tree does
(the image check compares that with the router), and the kernel splits the
firmware partition with the TP-Link parser, as on the router. Everything
else is the router image: its root filesystem read from the flash, preinit,
the settings partition (JFFS2 in rootfs_data) and sysupgrade.

1. TFTP install: the flash holds what the bootloader's TFTP recovery writes
   to the firmware partition; boot, config and factory hold random data. The
   first boot finds the partitions where the router's kernel finds them,
   boots the root filesystem from the flash and creates the settings file
   system.
2. The Wi-Fi password is set and survives a reboot.
3. sysupgrade as `nix run .#deploy` runs it, with the image's own upgrade
   code (also what the next deploy runs on the router): it writes the
   firmware partition with the kept settings appended and reboots.
4. The upgraded system boots from the flash with the settings restored and
   everything else replaced.
5. Outside the firmware partition the flash is unchanged, and the firmware
   partition holds the image.

What differs from the router: the kernel and the flash driver (block2mtd
instead of the SPI flash driver); the image's kernel modules do not load
into the QEMU kernel, so there is no radio, firewall, USB or network; and
the running system detects the QEMU machine's board, so sysupgrade is told
the router's.

Usage: flash_test.py CONFIG.json
"""

import hashlib
import json
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "vm"))

import firmware  # noqa: E402
from hardware import MTD_WRITEABLE, Hardware, Partition  # noqa: E402
from harness import assert_equal, run_tests  # noqa: E402
from machine import Machine  # noqa: E402

CONFIG = json.loads(pathlib.Path(sys.argv[1]).read_text())
EXPECT = CONFIG["expectations"]
FACTS = EXPECT["hardware"]
HW = Hardware(FACTS)
WORK = pathlib.Path(tempfile.mkdtemp())


def only(directory, pattern):
    matches = sorted(pathlib.Path(directory).glob(pattern))
    assert len(matches) == 1, f"expected one {pattern} in {directory}, got {matches}"
    return matches[0]


UPGRADE = only(CONFIG["image"], "*-squashfs-sysupgrade.bin").read_bytes()
RECOVERY = only(CONFIG["image"], "*-squashfs-tftp-recovery.bin").read_bytes()
# What the bootloader's TFTP recovery writes to the firmware partition.
WRITTEN = RECOVERY[HW.recovery["fileOffset"]:HW.recovery["fileOffset"] + HW.recovery["length"]]
KERNEL = only(CONFIG["qemuImage"], "*-vmlinux.elf")
FIRMWARE = HW.partition("firmware")
# The partitions of a flash holding the image, and so the numbers of the
# root and settings partitions (/dev/mtdblock<N>).
TABLE = HW.mtd_table(UPGRADE)
ROOTFS = [p.name for p in TABLE].index("rootfs")
SETTINGS = [p.name for p in TABLE].index("rootfs_data")
SETTINGS_OFFSET = firmware.rootfs_data_offset(UPGRADE, HW.erase_size)

FLASH = WORK / "flash.img"
# The sysupgrade image, on a second disk.
UPGRADE_DISK = WORK / "upgrade.img"

PASSWORD = "correct horse battery staple"
STATE = {}

# The router's command line, plus the simulated flash: the disk as a flash
# device with the router's name and erase block size, partitioned like the
# router's device tree partitions it.
COMMAND_LINE = " ".join([
    "console=ttyS0",
    FACTS["cmdline"]["builtin"],
    f"block2mtd.block2mtd=/dev/sda,{HW.erase_size},{HW.device}",
    HW.mtdparts(),
])


def random_bytes(name, size):
    """Content no write would reproduce (SHA-256 in counter mode)."""
    blocks = (hashlib.sha256(f"{name}:{i}".encode()).digest() for i in range((size + 31) // 32))
    return b"".join(blocks)[:size]


def tftp_installed_flash():
    """The flash after TFTP recovery: erased (0xff), boot, config and
    factory filled with random data, the recovery image in the firmware
    partition."""
    flash = bytearray(b"\xff" * HW.flash_size)
    for p in HW.partitions:
        if p.name != "firmware":
            flash[p.offset:p.offset + p.size] = random_bytes(p.name, p.size)
    at = HW.recovery["flashOffset"]
    flash[at:at + len(WRITTEN)] = WRITTEN
    return bytes(flash)


def boot():
    """Power the machine on and wait until it has booted from the flash.

    On a reboot QEMU exits (-no-reboot) and starts again on the same flash:
    the router reboots through its bootloader, and QEMU's warm reset of the
    malta machine leaves its kernel minutes slow reading the root
    filesystem."""
    STATE["boots"] = STATE.get("boots", 0) + 1
    machine = Machine(f"flash{STATE['boots']}", [
        CONFIG["qemu"], "-M", "malta", "-m", "256", "-no-reboot",
        "-kernel", str(KERNEL), "-append", COMMAND_LINE,
        "-drive", f"file={FLASH},format=raw,if=ide,index=0",
        "-drive", f"file={UPGRADE_DISK},format=raw,if=ide,index=1",
        "-nic", "none",
    ], WORK)
    STATE["machine"] = machine
    # The kernel mounted the root filesystem from the flash's rootfs part.
    machine.console.wait_for(rf"Mounted root \(squashfs filesystem\) readonly on device 31:{ROOTFS}\b", 600)
    machine.activate_shell(timeout=900)
    return machine


def sh(command, **kwargs):
    return STATE["machine"].shell(command, **kwargs)


def uci(key):
    return sh(f"uci -q get {key} || true").strip()


def mtd_table():
    """The flash partitions as the running kernel shows them. Without a
    device tree, the kernel splits the firmware partition by its name and
    adds the parts to the flash device, so their offsets are within the
    flash chip (the router's kernel shows them within the firmware
    partition)."""
    output = sh("""
        i=0
        while [ -e /sys/class/mtd/mtd$i ]; do
          d=/sys/class/mtd/mtd$i
          echo "$(cat $d/name) $(cat $d/offset) $(cat $d/size) $(cat $d/flags)"
          i=$((i + 1))
        done
    """)
    return [Partition(name, int(offset), int(size), bool(int(flags, 0) & MTD_WRITEABLE))
            for name, offset, size, flags in (line.split() for line in output.splitlines())]


def reboot(command="reboot"):
    """Run a command that reboots, and boot again. Returns the console
    output from the command to the restart."""
    machine = STATE["machine"]
    mark = machine.console.position()
    machine.send(command + "\n")
    restart = machine.console.wait_for(r"reboot: Restarting system", 900, mark)
    machine.process.wait(timeout=60)
    output = machine.console.text(mark, restart.end())
    boot()
    return output


def host_keys():
    return sh("sha256sum /etc/dropbear/dropbear_*_host_key")


def check_running_system(table_image):
    """What every boot from the flash must show. block2mtd is RAM-like
    (MTD_NO_ERASE), so the unaligned kernel and rootfs parts stay writable
    here, while the router's kernel makes them read-only."""
    assert_equal(mtd_table(), HW.mtd_table(table_image, erasable=False), "flash partitions (/sys/class/mtd)")
    # The settings live on the flash once the boot has finished: on the
    # first boot after a flash, after the settings file system is created.
    sh(f"while ! grep -q '^/dev/mtdblock{SETTINGS} /overlay jffs2 ' /proc/mounts; do sleep 1; done",
       timeout=300)
    assert_equal(sh("cat /etc/build-info"), EXPECT["revision"] + "\n", "/etc/build-info")
    left = sh("ls /etc/uci-defaults").split()
    script = pathlib.PurePath(EXPECT["scriptPath"]).name
    assert script not in left, f"{script} failed; uci-defaults left: {left}"
    assert_equal(uci("system.@system[0].hostname"), EXPECT["hostname"], "hostname")


# --- 1. TFTP install ----------------------------------------------------------

def test_first_boot_after_tftp_install():
    FLASH.write_bytes(tftp_installed_flash())
    UPGRADE_DISK.write_bytes(UPGRADE + bytes(-len(UPGRADE) % (1024 * 1024)))
    boot()
    check_running_system(WRITTEN)
    assert_equal(uci("wireless.ap.disabled"), "1", "access point without a password")


# --- 2. settings across a reboot ----------------------------------------------

def test_settings_survive_a_reboot():
    sh(f"printf '%s\\n' '{PASSWORD}' | wifi-password")
    # A file outside the kept settings, which the upgrade must remove.
    sh("echo stale > /etc/stale-file")
    STATE["host_keys"] = host_keys()
    reboot()
    check_running_system(WRITTEN)
    assert_equal(uci("wireless.ap.key"), PASSWORD, "Wi-Fi password after a reboot")
    assert_equal(sh("cat /etc/stale-file"), "stale\n", "a file in the settings after a reboot")
    assert_equal(host_keys(), STATE["host_keys"], "SSH host keys after a reboot")


# --- 3. and 4. sysupgrade ------------------------------------------------------

def test_sysupgrade_writes_the_flash_and_keeps_the_settings():
    # A managed setting changed by hand, which the upgrade must undo.
    sh("uci set system.@system[0].hostname=drifted && uci commit system")
    copied = sh(f"head -c {len(UPGRADE)} /dev/sdb > /tmp/sysupgrade.bin && sha256sum /tmp/sysupgrade.bin")
    assert_equal(copied.split()[0], hashlib.sha256(UPGRADE).hexdigest(), "image copied to the router")
    # The running kernel's device tree is the QEMU machine's: tell
    # sysupgrade and the upgrade code it runs the router's board.
    board = FACTS["board"]
    sh(f"echo '{board['compatible']}' > /tmp/sysinfo/board_name && echo '{board['model']}' > /tmp/sysinfo/model")
    # What `nix run .#deploy` runs.
    sh("sysupgrade -T /tmp/sysupgrade.bin")
    output = reboot("sysupgrade /tmp/sysupgrade.bin")
    for message in ["Performing system upgrade", "Appending jffs2 data from /tmp/sysupgrade.tgz to firmware",
                    "Upgrade completed"]:
        assert message in output, f"no {message!r} in the upgrade's output"


def test_upgraded_system_boots_with_the_settings():
    check_running_system(UPGRADE)
    assert_equal(uci("wireless.ap.key"), PASSWORD, "Wi-Fi password after the upgrade")
    assert_equal(uci("wireless.ap.disabled"), "0", "access point after the upgrade")
    assert_equal(host_keys(), STATE["host_keys"], "SSH host keys after the upgrade")
    assert_equal(sh("[ -e /etc/stale-file ] && echo kept || echo removed").strip(), "removed",
                 "a file outside the kept settings")


# --- 5. the flash itself ---------------------------------------------------------

def test_flash_outside_the_firmware_partition_is_unchanged():
    STATE["machine"].stop()
    flash = FLASH.read_bytes()
    changed = [p.name for p in HW.partitions
               if p.name != "firmware" and flash[p.offset:p.offset + p.size] != random_bytes(p.name, p.size)]
    assert not changed, f"partitions written to: {changed}"
    start = FIRMWARE.offset
    assert flash[start:start + SETTINGS_OFFSET] == UPGRADE[:SETTINGS_OFFSET], \
        "the firmware partition does not hold the image's header, kernel and root filesystem"


if __name__ == "__main__":
    try:
        run_tests([
            test_first_boot_after_tftp_install,
            test_settings_survive_a_reboot,
            test_sysupgrade_writes_the_flash_and_keeps_the_settings,
            test_upgraded_system_boots_with_the_settings,
            test_flash_outside_the_firmware_partition_is_unchanged,
        ])
    finally:
        if "machine" in STATE:
            STATE["machine"].stop()
