"""The router image and the QEMU image of the VM tests contain the same
packages, built the same way, and their kernels the same sandbox and flash
features.

Both are built from the same OpenWrt commit with the same toolchain and
package options (nix/source-build.nix), so every package both images contain
must have the same version and byte-identical files: programs, libraries,
scripts and data. That is what lets the VM tests stand in for the router.

Usage: parity_check.py CONFIG.json
"""

import hashlib
import json
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "lib"))

from harness import parse_manifest, run_tests  # noqa: E402
from rootfs import extract_rootfs  # noqa: E402

CONFIG = json.loads(pathlib.Path(sys.argv[1]).read_text())
WORK = pathlib.Path(tempfile.mkdtemp())

# The programs the VM tests exercise; they must be in both images, or the
# comparison would silently skip them.
EXERCISED = [
    "bin/busybox",
    "lib/libc.so",
    "sbin/netifd",
    "sbin/procd",
    "sbin/ubusd",
    "usr/bin/ucode",
    "usr/sbin/dnsmasq",
    "usr/sbin/dropbear",
    "usr/sbin/nft",
    "usr/sbin/odhcpd",
    "usr/sbin/hostapd",
]


# Programs the images add outside packages (the files overlay), the same for
# both machines.
ADDED = [
    "usr/bin/mcp-register",
    "usr/sbin/wifi-password",
    "usr/sbin/router-control",
    "etc/init.d/router-control",
]


def target_specific(package):
    """Packages that differ between targets by design, so not compared:
    the kernel and its modules (different kernels), base-files (the
    target's board detection, upgrade and preinit scripts) and mtd, which
    builds in the target's flash handling (-Dtarget_<board>, see
    package/system/mtd/Makefile; the QEMU machine has no flash)."""
    return package in ("kernel", "base-files", "mtd") or package.startswith("kmod-")


def only(directory, pattern):
    matches = sorted(pathlib.Path(directory).glob(pattern))
    assert len(matches) == 1, f"expected one {pattern} in {directory}, got {matches}"
    return matches[0]


def package_files(root):
    """{package: [file paths relative to root]} from the package file lists."""
    return {
        path.stem: [line.lstrip("/") for line in path.read_text().splitlines() if line]
        for path in (root / "lib/apk/packages").glob("*.list")
    }


def fingerprint(path):
    """What a file is: the target of a symlink, or the hash of a file."""
    if path.is_symlink():
        return "-> " + str(path.readlink())
    if path.is_file():
        return hashlib.sha256(path.read_bytes()).hexdigest()
    return "missing"


ROUTER_ROOT = extract_rootfs(
    only(CONFIG["router"], "*-squashfs-sysupgrade.bin"), WORK / "router", CONFIG["unsquashfs"])
QEMU_ROOT = extract_rootfs(
    only(CONFIG["qemu"], "*-rootfs-squashfs.img.gz"), WORK / "qemu", CONFIG["unsquashfs"])
ROUTER = package_files(ROUTER_ROOT)
QEMU = package_files(QEMU_ROOT)
SHARED = sorted(p for p in ROUTER.keys() & QEMU.keys() if not target_specific(p))


def test_exercised_programs_are_in_both_images():
    missing = {name: [p for p in EXERCISED if not (root / p).is_file()]
               for name, root in [("router", ROUTER_ROOT), ("QEMU", QEMU_ROOT)]}
    assert not any(missing.values()), f"missing programs: {missing}"


def test_added_programs_are_identical():
    differing = [p for p in ADDED
                 if not (ROUTER_ROOT / p).is_file()
                 or fingerprint(ROUTER_ROOT / p) != fingerprint(QEMU_ROOT / p)]
    assert not differing, f"added programs missing or different: {differing}"


# Kernel options that decide how the services' sandboxes work (vm test).
SANDBOX_KERNEL_OPTIONS = ["NAMESPACES", "UTS_NS", "IPC_NS", "PID_NS", "USER_NS", "NET_NS",
                          "SECCOMP", "SECCOMP_FILTER"]
# Kernel options of the flash code the flash test runs on the QEMU kernel
# in place of the router's: partitions and their splitting, the root
# device, and the file systems of the root and the settings.
FLASH_KERNEL_OPTIONS = [
    "MTD", "MTD_BLOCK", "MTD_CMDLINE_PARTS", "MTD_SPLIT_SUPPORT", "MTD_SPLIT_TPLINK_FW",
    "MTD_SPLIT_SQUASHFS_ROOT", "MTD_ROOTFS_ROOT_DEV",
    "SQUASHFS", "SQUASHFS_XZ", "SQUASHFS_FILE_CACHE", "SQUASHFS_FILE_DIRECT",
    "SQUASHFS_CHOICE_DECOMP_BY_MOUNT", "SQUASHFS_COMPILE_DECOMP_SINGLE",
    "SQUASHFS_COMPILE_DECOMP_MULTI", "SQUASHFS_COMPILE_DECOMP_MULTI_PERCPU",
    "SQUASHFS_DECOMP_SINGLE", "SQUASHFS_DECOMP_MULTI", "SQUASHFS_DECOMP_MULTI_PERCPU",
    "SQUASHFS_XATTR", "SQUASHFS_EMBEDDED", "SQUASHFS_FRAGMENT_CACHE_SIZE",
    "SQUASHFS_4K_DEVBLK_SIZE",
    "JFFS2_FS", "JFFS2_FS_DEBUG", "JFFS2_FS_WRITEBUFFER", "JFFS2_SUMMARY", "JFFS2_FS_XATTR",
    "JFFS2_COMPRESSION_OPTIONS", "JFFS2_ZLIB", "JFFS2_LZMA", "JFFS2_LZO", "JFFS2_RTIME",
    "JFFS2_RUBIN", "JFFS2_CMODE_NONE", "JFFS2_CMODE_PRIORITY", "JFFS2_CMODE_SIZE",
    "JFFS2_CMODE_FAVOURLZO",
    "OVERLAY_FS", "TMPFS",
]


def kernel_options(path, names):
    """{name: value} of the named options; "n" for one that is not set."""
    values = dict(line.split("=", 1) for line in pathlib.Path(path).read_text().splitlines()
                  if line.startswith("CONFIG_"))
    return {name: values.get(f"CONFIG_{name}", "n") for name in names}


def differing_kernel_options(names):
    router = kernel_options(CONFIG["routerKernelConfig"], names)
    qemu = kernel_options(CONFIG["qemuKernelConfig"], names)
    return {name: (router[name], qemu[name]) for name in names if router[name] != qemu[name]}


def test_kernels_have_the_same_sandbox_features():
    differing = differing_kernel_options(SANDBOX_KERNEL_OPTIONS)
    assert not differing, f"kernel options differ (router, QEMU): {differing}"


def test_kernels_have_the_same_flash_features():
    differing = differing_kernel_options(FLASH_KERNEL_OPTIONS)
    assert not differing, f"kernel options differ (router, QEMU): {differing}"


# OpenWrt kernel options that may differ: selected by packages only one of
# the machines has (the router's Wi-Fi driver, mt76, selects page pools).
KERNEL_OPTIONS_SELECTED_BY_PACKAGES = ["KERNEL_PAGE_POOL", "KERNEL_PAGE_POOL_STATS"]


def openwrt_kernel_options(path):
    """{name: value} of OpenWrt's kernel options (CONFIG_KERNEL_*, which
    override the kernel's configuration) in a build configuration."""
    values = {}
    for line in pathlib.Path(path).read_text().splitlines():
        if line.startswith("CONFIG_KERNEL_"):
            name, value = line[len("CONFIG_"):].split("=", 1)
            values[name] = value
        elif line.startswith("# CONFIG_KERNEL_") and line.endswith(" is not set"):
            values[line[len("# CONFIG_"):-len(" is not set")]] = "n"
    return values


def test_openwrt_kernel_options_are_the_same():
    """OpenWrt's kernel options are the same on both machines; many default
    differently on small-flash targets like the router (namespaces,
    cgroups, file system features), and the VM tests must not pass on a
    kernel feature the router lacks."""
    router = openwrt_kernel_options(CONFIG["routerBuildConfig"])
    qemu = openwrt_kernel_options(CONFIG["qemuBuildConfig"])
    differing = {name: (router.get(name, "n"), qemu.get(name, "n"))
                 for name in sorted(router.keys() | qemu.keys())
                 if router.get(name, "n") != qemu.get(name, "n")
                 and name not in KERNEL_OPTIONS_SELECTED_BY_PACKAGES}
    assert not differing, f"OpenWrt kernel options differ (router, QEMU): {differing}"


def test_router_has_the_kernel_modules_the_vm_test_loads():
    """Every kernel module package of the QEMU image, except its test
    tooling and emulated hardware, is in the router image too: otherwise
    the vm test could pass on a module the router lacks (a firewall
    match, a network feature)."""
    router = parse_manifest(only(CONFIG["router"], "*.manifest").read_text())
    qemu = parse_manifest(only(CONFIG["qemu"], "*.manifest").read_text())
    missing = sorted(p for p in qemu.keys() - router.keys()
                     if p.startswith("kmod-") and p not in CONFIG["qemuOnlyKmods"])
    assert not missing, f"kernel module packages only in the QEMU image: {missing}"


def test_shared_packages_have_the_same_versions():
    router = parse_manifest(only(CONFIG["router"], "*.manifest").read_text())
    qemu = parse_manifest(only(CONFIG["qemu"], "*.manifest").read_text())
    differing = {p: (router[p], qemu[p]) for p in SHARED if router[p] != qemu[p]}
    assert not differing, f"package versions differ (router, QEMU): {differing}"


def test_shared_packages_have_identical_files():
    print(f"comparing {len(SHARED)} packages, "
          f"{sum(len(ROUTER[p]) for p in SHARED)} files")
    print(f"only in the router image: {sorted(ROUTER.keys() - QEMU.keys())}")
    print(f"only in the QEMU image: {sorted(QEMU.keys() - ROUTER.keys())}")
    differing = {
        package: files
        for package in SHARED
        if (files := [f for f in ROUTER[package]
                      if fingerprint(ROUTER_ROOT / f) != fingerprint(QEMU_ROOT / f)])
    }
    assert not differing, f"files that differ between the router and the QEMU image: {differing}"


if __name__ == "__main__":
    run_tests([
        test_exercised_programs_are_in_both_images,
        test_added_programs_are_identical,
        test_kernels_have_the_same_sandbox_features,
        test_kernels_have_the_same_flash_features,
        test_openwrt_kernel_options_are_the_same,
        test_router_has_the_kernel_modules_the_vm_test_loads,
        test_shared_packages_have_the_same_versions,
        test_shared_packages_have_identical_files,
    ])
