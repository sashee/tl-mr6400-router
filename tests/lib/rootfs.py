"""Extract the squashfs root filesystem from an OpenWrt sysupgrade image."""

import pathlib
import subprocess

SQUASHFS_MAGIC = b"hsqs"


def squashfs_offset(image: bytes) -> int:
    offset = image.find(SQUASHFS_MAGIC)
    if offset < 0:
        raise ValueError("no squashfs found in image")
    return offset


def extract_rootfs(image_path, dest, unsquashfs="unsquashfs"):
    """Unpack the image's root filesystem into dest (must not exist)."""
    dest = pathlib.Path(dest)
    image = pathlib.Path(image_path).read_bytes()
    squashfs = dest.with_suffix(".squashfs")
    squashfs.write_bytes(image[squashfs_offset(image):])
    # -no-xattrs: the sandbox cannot set them; device nodes are not needed.
    subprocess.run(
        [unsquashfs, "-q", "-no-xattrs", "-d", str(dest), str(squashfs)],
        check=False,
        stdout=subprocess.DEVNULL,
    )
    squashfs.unlink()
    if not (dest / "etc" / "openwrt_release").exists():
        raise RuntimeError(f"extracting {image_path} failed")
    return dest
