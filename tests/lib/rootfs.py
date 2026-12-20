"""Extract the squashfs root filesystem from an OpenWrt image: a sysupgrade
image or a (gzipped) root filesystem image."""

import gzip
import pathlib
import struct
import subprocess

SQUASHFS_MAGIC = b"hsqs"


def squashfs_offset(image: bytes) -> int:
    offset = image.find(SQUASHFS_MAGIC)
    if offset < 0:
        raise ValueError("no squashfs found in image")
    return offset


def squashfs_end(image: bytes) -> int:
    """Offset of the first byte after the squashfs (its bytes_used field)."""
    offset = squashfs_offset(image)
    return offset + struct.unpack("<Q", image[offset + 40:offset + 48])[0]


def extract_rootfs(image_path, dest, unsquashfs="unsquashfs"):
    """Unpack the image's root filesystem into dest (must not exist)."""
    dest = pathlib.Path(dest)
    image = pathlib.Path(image_path).read_bytes()
    if image[:2] == b"\x1f\x8b":
        image = gzip.decompress(image)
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
