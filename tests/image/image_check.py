"""Static checks of the router image: size, packages and files.

Usage: image_check.py CONFIG.json
"""

import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "lib"))

from harness import assert_equal, parse_manifest, run_tests  # noqa: E402
from rootfs import extract_rootfs, squashfs_end  # noqa: E402

CONFIG = json.loads(pathlib.Path(sys.argv[1]).read_text())
EXPECT = CONFIG["expectations"]
IMAGE_DIR = pathlib.Path(CONFIG["image"])


def only(pattern):
    matches = sorted(IMAGE_DIR.glob(pattern))
    assert len(matches) == 1, f"expected one {pattern} in {IMAGE_DIR}, got {matches}"
    return matches[0]


SYSUPGRADE = only("*-squashfs-sysupgrade.bin")
MANIFEST = parse_manifest(only("*.manifest").read_text())
ROOT = extract_rootfs(SYSUPGRADE, pathlib.Path(tempfile.mkdtemp()) / "root", CONFIG["unsquashfs"])


def test_image_fits_in_flash():
    size = SYSUPGRADE.stat().st_size
    assert size <= EXPECT["maxImageBytes"], f"image is {size} bytes, limit {EXPECT['maxImageBytes']}"
    print(f"image size {size} bytes, {EXPECT['maxImageBytes'] - size} bytes left for settings")


# The bootloader's TFTP recovery (U-Boot 1.1.3 of the stock firmware) skips
# the first 128 KiB of tp_recovery.bin and writes the next 0x7a0000 bytes to
# the firmware partition.
RECOVERY_SKIPPED = 128 * 1024
# The TP-Link header in front of the kernel; its factory and upgrade variants
# differ.
TPLINK_HEADER = 0x200


def test_tftp_recovery_image_installs_the_tested_firmware():
    """What TFTP recovery writes is the sysupgrade image's kernel and root
    filesystem, which the other checks test."""
    recovery = only("*-squashfs-tftp-recovery.bin").read_bytes()
    assert_equal(len(recovery), RECOVERY_SKIPPED + EXPECT["maxImageBytes"],
                 "size of the TFTP recovery image")
    assert recovery[:RECOVERY_SKIPPED] == bytes(RECOVERY_SKIPPED), \
        "the 128 KiB the bootloader skips are not padding"
    firmware = recovery[RECOVERY_SKIPPED:]
    upgrade = SYSUPGRADE.read_bytes()
    end = squashfs_end(upgrade)
    assert firmware[TPLINK_HEADER:end] == upgrade[TPLINK_HEADER:end], \
        "the TFTP recovery image's kernel and root filesystem differ from the sysupgrade image's"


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


def test_build_info_records_the_commit():
    """/etc/build-info holds this repository's commit: the full hash, with
    "-dirty" for a build with uncommitted changes, and nothing else."""
    build_info = (ROOT / "etc/build-info").read_text()
    assert re.fullmatch(r"[0-9a-f]{40}(-dirty)?\n", build_info), \
        f"/etc/build-info is not a commit hash: {build_info!r}"
    assert_equal(build_info, EXPECT["revision"] + "\n", "/etc/build-info")


def test_mcp_register_is_a_position_independent_executable():
    """mcp-register is a PIE for the router's CPU whose dynamic loader and
    libraries are in the image."""
    path = ROOT / "usr/bin/mcp-register"
    assert os.access(path, os.X_OK), f"{path} is not executable"
    elf = subprocess.run(
        [CONFIG["readelf"], "--file-header", "--program-headers", "--dynamic", "--wide", str(path)],
        capture_output=True, text=True, check=True).stdout
    assert re.search(r"^\s*Type:\s+DYN ", elf, re.M), "mcp-register is not position-independent"
    assert re.search(r"^\s*Machine:\s+MIPS", elf, re.M), "mcp-register is not a MIPS program"
    interpreter = re.search(r"program interpreter: (\S+)\]", elf).group(1)
    libraries = re.findall(r"\(NEEDED\)\s+Shared library: \[(\S+)\]", elf)
    # Where musl's loader finds the libraries.
    candidates = [[interpreter], *([f"/lib/{lib}", f"/usr/lib/{lib}"] for lib in libraries)]
    missing = [paths[0] for paths in candidates
               if not any(os.path.lexists(ROOT / p.lstrip("/")) for p in paths)]
    assert not missing, f"not in the image: {missing}"
    print(f"mcp-register is {path.stat().st_size} bytes, needs {interpreter} and {libraries}")


if __name__ == "__main__":
    run_tests([
        test_image_fits_in_flash,
        test_tftp_recovery_image_installs_the_tested_firmware,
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
        test_build_info_records_the_commit,
        test_mcp_register_is_a_position_independent_executable,
    ])
