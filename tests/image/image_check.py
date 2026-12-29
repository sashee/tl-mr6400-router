"""Static checks of the router image: size, packages and files, and the
firmware against what the real router showed (nix/hardware.nix): what
its bootloader reads and starts, the kernel's device tree, flash
partitions, drivers and modules.

Usage: image_check.py CONFIG.json
"""

import json
import os
import pathlib
import re
import struct
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "lib"))

import firmware  # noqa: E402
from hardware import Hardware, num  # noqa: E402
from harness import assert_equal, parse_manifest, run_tests  # noqa: E402
from kmod import Modules, normalize  # noqa: E402
from rootfs import extract_rootfs, squashfs_end, squashfs_offset  # noqa: E402

CONFIG = json.loads(pathlib.Path(sys.argv[1]).read_text())
EXPECT = CONFIG["expectations"]
IMAGE_DIR = pathlib.Path(CONFIG["image"])
HW = Hardware(EXPECT["hardware"])
FACTS = EXPECT["hardware"]


def only(pattern):
    matches = sorted(IMAGE_DIR.glob(pattern))
    assert len(matches) == 1, f"expected one {pattern} in {IMAGE_DIR}, got {matches}"
    return matches[0]


SYSUPGRADE = only("*-squashfs-sysupgrade.bin")
UPGRADE = SYSUPGRADE.read_bytes()
RECOVERY = only("*-squashfs-tftp-recovery.bin").read_bytes()
# What the bootloader's TFTP recovery writes to the firmware partition.
WRITTEN = RECOVERY[HW.recovery["fileOffset"]:HW.recovery["fileOffset"] + HW.recovery["length"]]
MANIFEST = parse_manifest(only("*.manifest").read_text())
ROOT = extract_rootfs(SYSUPGRADE, pathlib.Path(tempfile.mkdtemp()) / "root", CONFIG["unsquashfs"])
KERNEL = firmware.kernel(UPGRADE)
DEVICE_TREE = KERNEL.device_tree
FIRMWARE_PARTITION = HW.partition("firmware")


def kernel_config():
    """{option: value} of the router kernel's configuration, without the
    CONFIG_ prefix; "n" for an option that is not set."""
    values = {}
    for line in pathlib.Path(CONFIG["kernelConfig"]).read_text().splitlines():
        if line.startswith("CONFIG_"):
            name, value = line[len("CONFIG_"):].split("=", 1)
            values[name] = value.strip('"')
        elif line.startswith("# CONFIG_") and line.endswith(" is not set"):
            values[line[len("# CONFIG_"):-len(" is not set")]] = "n"
    return values


KERNEL_CONFIG = kernel_config()
# {symbol: address} of the router kernel (System.map).
SYMBOLS = {
    fields[2]: int(fields[0], 16)
    for fields in (line.split() for line in pathlib.Path(CONFIG["kernelSymbols"]).read_text().splitlines())
    if len(fields) == 3
}
MODULES = Modules(ROOT)


def test_image_fits_in_flash():
    size = SYSUPGRADE.stat().st_size
    assert size <= EXPECT["maxImageBytes"], f"image is {size} bytes, limit {EXPECT['maxImageBytes']}"
    print(f"image size {size} bytes, {EXPECT['maxImageBytes'] - size} bytes left for settings")
    assert_equal(EXPECT["maxImageBytes"], FIRMWARE_PARTITION.size,
                 "the OpenWrt profile's IMAGE_SIZE against the router's firmware partition")


def test_tftp_recovery_image_installs_the_tested_firmware():
    """What TFTP recovery writes is the sysupgrade image's header, kernel
    and root filesystem, which the other checks test, followed by the
    marker that makes the first boot create the settings partition."""
    skipped = HW.recovery["fileOffset"]
    assert_equal(len(RECOVERY), skipped + HW.recovery["length"], "size of the TFTP recovery image")
    assert_equal(HW.recovery["length"], FIRMWARE_PARTITION.size,
                 "bytes the bootloader writes against the firmware partition")
    assert_equal(HW.recovery["flashOffset"], FIRMWARE_PARTITION.offset,
                 "where the bootloader writes against the firmware partition")
    assert RECOVERY[:skipped] == bytes(skipped), \
        "the bytes the bootloader skips are not padding"
    start = firmware.HEADER_SIZE
    end = squashfs_end(UPGRADE)
    assert WRITTEN[start:end] == UPGRADE[start:end], \
        "the TFTP recovery image's kernel and root filesystem differ from the sysupgrade image's"


def test_firmware_header_is_what_the_bootloader_and_the_kernel_read():
    """The TP-Link header in front of the kernel, in both images: the
    router's hardware id, the load address and entry point the bootloader
    jumps to, and the kernel and root filesystem where the kernel's
    partition parser (mtdsplit_tplink) looks for them."""
    expected = FACTS["boot"]["header"]
    for name, image in [("sysupgrade", UPGRADE), ("TFTP recovery", WRITTEN)]:
        h = firmware.header(image)
        what = f"{name} image header"
        assert_equal(h.version, expected["version"], f"{what}: version")
        assert_equal(h.hw_id, num(expected["hwId"]), f"{what}: hardware id")
        assert_equal(h.hw_rev, num(expected["hwRev"]), f"{what}: hardware revision")
        assert_equal(h.hw_ver_add, num(expected["hwVerAdd"]), f"{what}: hardware version add")
        assert_equal(h.kernel_la, num(FACTS["boot"]["loadAddress"]), f"{what}: load address")
        assert_equal(h.kernel_ep, num(FACTS["boot"]["entryPoint"]), f"{what}: entry point")
        assert_equal(h.fw_length, FIRMWARE_PARTITION.size, f"{what}: firmware length")
        # mtdsplit_tplink refuses any other kernel offset.
        assert_equal(h.kernel_ofs, firmware.HEADER_SIZE, f"{what}: kernel offset")
        assert h.kernel_ofs + h.kernel_len <= h.rootfs_ofs, f"{what}: the kernel overlaps the root filesystem"
        # Elsewhere, mtdsplit_tplink would search for a root filesystem.
        assert_equal(h.rootfs_ofs, squashfs_offset(image), f"{what}: root filesystem offset")
        assert_equal(image[h.kernel_ofs:h.kernel_ofs + h.kernel_len], KERNEL.compressed,
                     f"{what}: kernel")


def test_bootloader_reads_the_whole_kernel():
    """The bootloader reads the header's kernel length little-endian,
    although it is stored big-endian, and stops decompressing there. The
    byte-swapped length must cover the LZMA stream; it does not when the
    length's lowest byte is 0 (about one kernel in 256), and the router
    would then reset in a loop ("LZMA ERROR")."""
    h = firmware.header(UPGRADE)
    limit = struct.unpack("<I", struct.pack(">I", h.kernel_len))[0]
    stream = len(KERNEL.compressed) - len(KERNEL.unused)
    assert limit >= stream, (
        f"the bootloader would stop after {limit:#x} of the kernel's {stream:#x} bytes "
        f"(kernel length {h.kernel_len:#x} read byte-swapped)")


def test_bootloader_can_decompress_the_kernel():
    """The bootloader's LZMA decoder needs the uncompressed size in the
    stream's header and room for its probability table, decompresses to
    the load address up to the size in the header, and its stack lies
    above the kernel."""
    lc, lp, _ = KERNEL.lzma_lc_lp_pb
    print(f"kernel: {len(KERNEL.compressed)} bytes compressed, {len(KERNEL.image)} uncompressed, "
          f"LZMA lc={lc} lp={lp}")
    assert KERNEL.lzma_properties < 225, f"invalid LZMA properties byte {KERNEL.lzma_properties}"
    assert lc + lp <= FACTS["boot"]["lzmaMaxLcPlusLp"], \
        f"LZMA lc + lp = {lc + lp}: the decoder's probability table does not fit in its heap"
    assert_equal(KERNEL.lzma_size, len(KERNEL.image), "uncompressed size in the kernel's LZMA header")
    assert not KERNEL.unused, f"{len(KERNEL.unused)} bytes after the kernel's LZMA stream"
    end = num(FACTS["boot"]["loadAddress"]) + len(KERNEL.image)
    assert end <= num(FACTS["boot"]["maxKernelEnd"]), \
        f"the uncompressed kernel ends at {end:#x}, into the bootloader's stack"


def test_kernel_starts_at_the_entry_point():
    """The bootloader jumps to the entry point of the uncompressed kernel
    at the load address. From there, no-ops (zero words) lead to a jump to
    the kernel's entry code (CONFIG_BOOT_RAW), and the kernel finds the
    device tree where it expects it (__appended_dtb)."""
    load = num(FACTS["boot"]["loadAddress"])
    offset = num(FACTS["boot"]["entryPoint"]) - load
    words = struct.iter_unpack("<I", KERNEL.image[offset:offset + 0x10000])
    jump = next((w for (w,) in words if w != 0), None)
    assert jump is not None, "only zeros after the entry point"
    assert_equal(jump >> 26, 2, "opcode of the first instruction after the entry point (j)")
    target = (load & 0xF0000000) | ((jump & 0x03FFFFFF) << 2)
    assert_equal(target, SYMBOLS["kernel_entry"], "jump target at the entry point")
    assert_equal(load + KERNEL.dtb_offset, SYMBOLS["__appended_dtb"],
                 "address of the device tree appended to the kernel")


def test_device_tree_is_the_routers():
    board = FACTS["board"]
    assert_equal(DEVICE_TREE.strings("compatible")[0], board["compatible"], "board (device tree compatible)")
    assert_equal(DEVICE_TREE.string("model"), board["model"], "device tree model")


def test_kernel_command_line_is_the_routers():
    """The console the failsafe login uses and the root filesystem types."""
    assert_equal(DEVICE_TREE.child("chosen").string("bootargs"), FACTS["cmdline"]["bootargs"],
                 "device tree bootargs")
    for option, value in [("MIPS_CMDLINE_FROM_DTB", "y"), ("CMDLINE_BOOL", "y"),
                          ("CMDLINE", FACTS["cmdline"]["builtin"])]:
        assert_equal(KERNEL_CONFIG.get(option, "n"), value, f"kernel option {option}")


def device_tree_partitions():
    tables = DEVICE_TREE.with_compatible("fixed-partitions")
    assert len(tables) == 1, f"expected one flash partition table, got {[p for p, _ in tables]}"
    partitions = []
    for node in tables[0][1].children:
        offset, size = node.cells("reg")
        partitions.append({
            "name": node.string("label"), "offset": offset, "size": size,
            "readOnly": "read-only" in node.props, "compatible": node.string("compatible"),
        })
    return partitions


def test_flash_partitions_are_the_routers():
    """The kernel's flash partitions are the router's: an upgrade writes
    the firmware partition, so a different table would overwrite the
    bootloader or this unit's calibration data (factory)."""
    expected = [
        {"name": p["name"], "offset": num(p["offset"]), "size": num(p["size"]),
         "readOnly": p["readOnly"], "compatible": p.get("compatible")}
        for p in FACTS["flash"]["partitions"]
    ]
    assert_equal(device_tree_partitions(), expected, "flash partitions in the device tree")
    end = 0
    for p in HW.partitions:
        assert p.offset >= end, f"partition {p.name} overlaps the one before it"
        assert p.offset % HW.erase_size == 0 and p.size % HW.erase_size == 0, \
            f"partition {p.name} is not aligned to erase blocks"
        end = p.offset + p.size
    assert end <= HW.flash_size, "the partitions do not fit in the flash chip"


def test_settings_partition_is_large_enough_and_marked():
    """The settings partition (rootfs_data) begins at the erase block after
    the root filesystem. It starts with the marker that makes the first
    boot create the settings file system there (TFTP recovery) or replace
    it with the kept settings (sysupgrade)."""
    offset = firmware.rootfs_data_offset(UPGRADE, HW.erase_size)
    size = FIRMWARE_PARTITION.size - offset
    print(f"settings partition: {size // 1024} KiB")
    assert size >= num(FACTS["minSettingsBytes"]), \
        f"settings partition is {size} bytes, less than {num(FACTS['minSettingsBytes'])}"
    for name, image in [("sysupgrade", UPGRADE), ("TFTP recovery", WRITTEN)]:
        assert_equal(image[offset:offset + 4], firmware.JFFS2_EOF_MARKER,
                     f"marker at the start of the settings partition ({name} image)")


def loaded_at_boot(module):
    """A module kmodloader loads at boot: listed in /etc/modules.d or
    /etc/modules-boot.d, or a dependency of one that is."""
    return normalize(module) in MODULES.closure(MODULES.autoload | MODULES.boot)


def driver_problem(device):
    """Why the device's driver would not run on the router, or None."""
    if "option" in device:
        value = KERNEL_CONFIG.get(device["option"], "n")
        return None if value == "y" else f"kernel option {device['option']} is {value}, not built in"
    module = device["module"]
    if normalize(module) in MODULES.builtin:
        return None
    if normalize(module) not in MODULES.info:
        return f"module {module} is not in the image"
    if not loaded_at_boot(module):
        return f"module {module} is not loaded at boot"
    return None


def test_router_devices_have_their_drivers():
    """Every device the router's drivers bound to is in the device tree,
    enabled, with the compatible its driver matches, and the driver is
    built in or loaded at boot."""
    nodes = dict(DEVICE_TREE.walk())
    problems = []
    for device in FACTS["devices"]:
        what = f"{device['what']} ({device['node']})"
        node = nodes.get(device["node"])
        if node is None:
            problems.append(f"{what}: not in the device tree")
            continue
        if not node.enabled():
            problems.append(f"{what}: disabled in the device tree")
        if device["compatible"] not in node.strings("compatible"):
            problems.append(f"{what}: compatible {node.strings('compatible')}, not {device['compatible']}")
        if (problem := driver_problem(device)):
            problems.append(f"{what}: {problem}")
    assert not problems, "\n".join(problems)


KEY_RESTART = 0x198


def test_failsafe_mode_can_be_entered():
    """Failsafe mode is the way in when the settings lock SSH out: the
    reset button, pressed while preinit waits, starts it. Its driver must
    load before the settings (modules-boot.d), and the button must send
    KEY_RESTART."""
    keys = [node for _, node in DEVICE_TREE.with_compatible("gpio-keys")]
    codes = {c.string("label"): c.cells("linux,code") for k in keys for c in k.children}
    assert_equal(codes.get("reset"), [KEY_RESTART], "key code of the reset button")
    missing = [m for m in FACTS["bootModules"]
               if normalize(m) not in MODULES.closure(MODULES.boot) and normalize(m) not in MODULES.builtin]
    assert not missing, f"not loaded in preinit (/etc/modules-boot.d): {missing}"
    assert "led-failsafe" in DEVICE_TREE.child("aliases").props, "no failsafe LED (device tree alias)"
    for script in ["30_failsafe_wait", "99_10_failsafe_login", "99_10_failsafe_dropbear"]:
        assert (ROOT / "lib/preinit" / script).is_file(), f"preinit script {script} missing"


def test_kernel_has_the_features_the_router_boots_with():
    problems = [
        f"{option} ({purpose}) is {KERNEL_CONFIG.get(option, 'n')}"
        for purpose, options in FACTS["kernelOptions"].items()
        for option in options
        if KERNEL_CONFIG.get(option, "n") != "y"
    ]
    assert not problems, "not built into the router kernel:\n" + "\n".join(problems)


def test_kernel_modules_load_on_the_router_kernel():
    """Every module is for this kernel (its vermagic), and everything it
    depends on is in the image or built in."""
    release = re.search(rb"Linux version (\S+) ", KERNEL.image).group(1).decode()
    assert_equal(MODULES.release, release, "directory of the kernel modules (/lib/modules/<release>)")
    wrong = {n: i.get("vermagic") for n, i in MODULES.info.items()
             if not i.get("vermagic", [""])[0].startswith(release + " ")}
    assert not wrong, f"modules not built for kernel {release}: {wrong}"
    missing = {n: sorted(d for d in MODULES.depends(n) if not MODULES.available(d)) for n in MODULES.info}
    missing = {n: d for n, d in missing.items() if d}
    assert not missing, f"modules whose dependencies are missing: {missing}"


def test_kernel_modules_of_the_router_functions():
    problems = [
        f"{module} ({function}): " + ("not in the image" if not MODULES.available(module)
                                      else "not loaded at boot")
        for function, modules in FACTS["modules"].items()
        for module in modules
        if not MODULES.available(module)
        or (normalize(module) in MODULES.info and not loaded_at_boot(module))
    ]
    assert not problems, "\n".join(problems)


def test_firmware_files_of_the_drivers():
    missing = [f for f in FACTS["firmwareFiles"]
               if not (ROOT / "lib/firmware" / f).is_file() or (ROOT / "lib/firmware" / f).stat().st_size == 0]
    assert not missing, f"missing from /lib/firmware: {missing}"


def test_upgrade_metadata_is_accepted_by_the_router():
    """`sysupgrade -T` on the router, which runs the installed image's
    check, compares the image's metadata with its board and its
    compat_version."""
    start = firmware.rootfs_data_offset(UPGRADE, HW.erase_size) + 4
    metadata, _ = json.JSONDecoder().raw_decode(UPGRADE[UPGRADE.index(b"{", start):].decode(errors="replace"))
    assert FACTS["board"]["compatible"] in metadata["supported_devices"], \
        f"the image does not list the router's board: {metadata['supported_devices']}"
    assert_equal(metadata["compat_version"], FACTS["compatVersion"], "compat_version of the image")


def test_removed_packages_are_absent():
    present = sorted(set(EXPECT["forbiddenPackages"]) & MANIFEST.keys())
    assert not present, f"forbidden packages in image: {present}"


def test_no_web_interface():
    luci = sorted(p for p in MANIFEST if p.startswith("luci"))
    assert not luci, f"LuCI packages in image: {luci}"
    assert not (ROOT / "www" / "cgi-bin").exists(), "a CGI web interface is installed"


def test_no_package_manager():
    for path in ["usr/bin/apk", "bin/opkg", "usr/bin/opkg"]:
        assert not (ROOT / path).exists(), f"{path} is in the image"


def test_no_wifi_client():
    """The router never connects to Wi-Fi as a client."""
    clients = sorted(p for p in MANIFEST if p.startswith(("wpad", "wpa-supplicant")))
    assert not clients, f"Wi-Fi client packages in image: {clients}"
    assert not os.path.lexists(ROOT / "usr/sbin/wpa_supplicant"), "wpa_supplicant is in the image"


def test_required_packages_are_present():
    missing = sorted(set(EXPECT["requiredPackages"]) - MANIFEST.keys())
    assert not missing, f"packages missing from image (a failed install is ignored by the builder): {missing}"


def test_dropbear_is_built_with_the_required_options():
    """OpenWrt leaves Ed25519 and post-quantum key exchange out of dropbear on
    small-flash targets like this one; the build must turn them on."""
    config = pathlib.Path(CONFIG["buildConfig"]).read_text().splitlines()
    missing = [o for o in EXPECT["dropbearOptions"] if f"CONFIG_{o}=y" not in config]
    assert not missing, f"dropbear options not enabled in the build configuration: {missing}"
    assert os.access(ROOT / "usr/sbin/dropbear", os.X_OK), "dropbear is not executable"


def test_dropbear_supports_ed25519_and_post_quantum_kex():
    binary = (ROOT / "usr/sbin/dropbear").read_bytes()
    for algorithm in ["ssh-ed25519", *EXPECT["postQuantumKex"]]:
        assert algorithm.encode() + b"\0" in binary, f"dropbear lacks {algorithm}"


# What the services' sandboxes (procd jails, run by ujail) need from the
# kernel, and the namespaces none of them needs, which stay off.
SANDBOX_KERNEL_CONFIG = [
    "CONFIG_NAMESPACES=y",
    "CONFIG_UTS_NS=y",
    "CONFIG_IPC_NS=y",
    "CONFIG_PID_NS=y",
    "# CONFIG_USER_NS is not set",
    "# CONFIG_NET_NS is not set",
]


def test_kernel_supports_the_service_sandboxes():
    config = pathlib.Path(CONFIG["kernelConfig"]).read_text().splitlines()
    missing = [line for line in SANDBOX_KERNEL_CONFIG if line not in config]
    assert not missing, f"not in the router kernel's configuration: {missing}"
    assert os.access(ROOT / "sbin/ujail", os.X_OK), "ujail, which runs the sandboxes, is not in the image"


def test_configuration_script_is_installed():
    script = ROOT / EXPECT["scriptPath"].lstrip("/")
    assert script.is_file(), f"{script} missing"
    text = script.read_text()
    for key in EXPECT["authorizedKeys"]:
        assert key in text, f"authorized key missing from {script}: {key}"


def test_wifi_password_helper_is_executable():
    assert os.access(ROOT / "usr/sbin/wifi-password", os.X_OK)


def test_history_seed_runs_after_histfile_is_set():
    """The login script that puts the mcp-register command into the shell
    history is in the router image (the vm test logs in to the QEMU image
    and presses the up arrow), and /etc/profile sources it after every
    profile.d script that sets HISTFILE: in byte order, as ash sorts."""
    seed = ROOT / EXPECT["historySeedPath"].lstrip("/")
    assert seed.is_file(), f"{seed} missing"
    assert EXPECT["historyCommand"] in seed.read_text(), f"{seed} lacks the command"
    later = [p.name for p in seed.parent.glob("*.sh")
             if p != seed and "HISTFILE" in p.read_text() and p.name.encode() > seed.name.encode()]
    assert not later, f"set HISTFILE after {seed.name}: {later}"


def test_build_info_records_the_commit():
    """/etc/build-info holds this repository's commit: the full hash, with
    "-dirty" for a build with uncommitted changes, and nothing else."""
    build_info = (ROOT / "etc/build-info").read_text()
    assert re.fullmatch(r"[0-9a-f]{40}(-dirty)?\n", build_info), \
        f"/etc/build-info is not a commit hash: {build_info!r}"
    assert_equal(build_info, EXPECT["revision"] + "\n", "/etc/build-info")


def check_position_independent_executable(relative):
    """A PIE for the router's CPU whose dynamic loader and libraries are in the image."""
    path = ROOT / relative
    assert os.access(path, os.X_OK), f"{path} is not executable"
    elf = subprocess.run(
        [CONFIG["readelf"], "--file-header", "--program-headers", "--dynamic", "--wide", str(path)],
        capture_output=True, text=True, check=True).stdout
    assert re.search(r"^\s*Type:\s+DYN ", elf, re.M), f"{relative} is not position-independent"
    assert re.search(r"^\s*Machine:\s+MIPS", elf, re.M), f"{relative} is not a MIPS program"
    interpreter = re.search(r"program interpreter: (\S+)\]", elf).group(1)
    libraries = re.findall(r"\(NEEDED\)\s+Shared library: \[(\S+)\]", elf)
    # Where musl's loader finds the libraries.
    candidates = [[interpreter], *([f"/lib/{lib}", f"/usr/lib/{lib}"] for lib in libraries)]
    missing = [paths[0] for paths in candidates
               if not any(os.path.lexists(ROOT / p.lstrip("/")) for p in paths)]
    assert not missing, f"not in the image: {missing}"
    print(f"{relative} is {path.stat().st_size} bytes, needs {interpreter} and {libraries}")


def test_mcp_register_is_a_position_independent_executable():
    check_position_independent_executable("usr/bin/mcp-register")


def test_control_program_is_a_position_independent_executable():
    check_position_independent_executable("usr/sbin/router-control")


def test_control_program_starts_at_boot_and_is_restarted():
    """procd runs router-control with the built-in configuration only (no test options),
    restarts it a minute after it exits without limit, and it is started at boot."""
    script = (ROOT / "etc/init.d/router-control").read_text()
    commands = re.findall(r"^\s*procd_set_param command (.*)$", script, re.M)
    assert_equal(commands, ["/usr/sbin/router-control"], "command")
    respawn = re.findall(r"^\s*procd_set_param respawn (.*)$", script, re.M)
    assert_equal(respawn, ["3600 60 0"], "respawn threshold, delay and retries")
    link = ROOT / "etc/rc.d/S95router-control"
    assert link.is_symlink() and os.readlink(link) == "../init.d/router-control", "not started at boot"


if __name__ == "__main__":
    run_tests([
        test_image_fits_in_flash,
        test_tftp_recovery_image_installs_the_tested_firmware,
        test_firmware_header_is_what_the_bootloader_and_the_kernel_read,
        test_bootloader_reads_the_whole_kernel,
        test_bootloader_can_decompress_the_kernel,
        test_kernel_starts_at_the_entry_point,
        test_device_tree_is_the_routers,
        test_kernel_command_line_is_the_routers,
        test_flash_partitions_are_the_routers,
        test_settings_partition_is_large_enough_and_marked,
        test_upgrade_metadata_is_accepted_by_the_router,
        test_router_devices_have_their_drivers,
        test_failsafe_mode_can_be_entered,
        test_kernel_has_the_features_the_router_boots_with,
        test_kernel_modules_load_on_the_router_kernel,
        test_kernel_modules_of_the_router_functions,
        test_firmware_files_of_the_drivers,
        test_removed_packages_are_absent,
        test_no_web_interface,
        test_no_package_manager,
        test_no_wifi_client,
        test_required_packages_are_present,
        test_dropbear_is_built_with_the_required_options,
        test_dropbear_supports_ed25519_and_post_quantum_kex,
        test_kernel_supports_the_service_sandboxes,
        test_configuration_script_is_installed,
        test_wifi_password_helper_is_executable,
        test_history_seed_runs_after_histfile_is_set,
        test_build_info_records_the_commit,
        test_mcp_register_is_a_position_independent_executable,
        test_control_program_is_a_position_independent_executable,
        test_control_program_starts_at_boot_and_is_restarted,
    ])
