"""Static checks of the router image: size, packages and files.

Usage: image_check.py CONFIG.json
"""

import hashlib
import json
import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "lib"))

from harness import assert_equal, parse_manifest, run_tests  # noqa: E402
from rootfs import extract_rootfs  # noqa: E402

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


def test_tftp_recovery_image_exists():
    assert only("*-squashfs-tftp-recovery.bin").stat().st_size > 0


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


def test_required_packages_are_present():
    missing = sorted(set(EXPECT["requiredPackages"]) - MANIFEST.keys())
    assert not missing, f"packages missing from image (a failed install is ignored by the builder): {missing}"


def test_dropbear_is_the_rebuilt_binary():
    in_image = (ROOT / "usr/sbin/dropbear").read_bytes()
    built = pathlib.Path(CONFIG["dropbear"]).read_bytes()
    assert_equal(hashlib.sha256(in_image).hexdigest(), hashlib.sha256(built).hexdigest(),
                 "sha256 of /usr/sbin/dropbear")
    assert os.access(ROOT / "usr/sbin/dropbear", os.X_OK), "dropbear is not executable"


def test_dropbear_supports_ed25519_and_post_quantum_kex():
    binary = (ROOT / "usr/sbin/dropbear").read_bytes()
    for algorithm in ["ssh-ed25519", *EXPECT["postQuantumKex"]]:
        assert algorithm.encode() + b"\0" in binary, f"dropbear lacks {algorithm}"


def test_configuration_script_is_installed():
    script = ROOT / EXPECT["scriptPath"].lstrip("/")
    assert script.is_file(), f"{script} missing"
    text = script.read_text()
    for key in EXPECT["authorizedKeys"]:
        assert key in text, f"authorized key missing from {script}: {key}"


def test_wifi_password_helper_is_executable():
    assert os.access(ROOT / "usr/sbin/wifi-password", os.X_OK)


if __name__ == "__main__":
    run_tests([
        test_image_fits_in_flash,
        test_tftp_recovery_image_exists,
        test_removed_packages_are_absent,
        test_no_web_interface,
        test_no_package_manager,
        test_required_packages_are_present,
        test_dropbear_is_the_rebuilt_binary,
        test_dropbear_supports_ed25519_and_post_quantum_kex,
        test_configuration_script_is_installed,
        test_wifi_password_helper_is_executable,
    ])
