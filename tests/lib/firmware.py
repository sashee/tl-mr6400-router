"""The router's firmware as the bootloader and the kernel see it.

The firmware partition starts with a TP-Link firmware header (version 3,
written by OpenWrt's mktplinkfw2), followed by the LZMA-compressed kernel
with the device tree appended, the squashfs root filesystem and, on the next
erase block, the 0xdeadc0de marker where the settings partition
(rootfs_data) begins.

Sources: firmware-utils src/mktplinkfw2.c (writes the header),
target/linux/generic/files/drivers/mtd/mtdsplit/mtdsplit_tplink.c (the
kernel's reading of it) and mtdsplit_squashfs.c (rootfs_data).
"""

import lzma
import struct
from dataclasses import dataclass

import fdt
from rootfs import squashfs_end, squashfs_offset

HEADER_SIZE = 0x200
JFFS2_EOF_MARKER = bytes.fromhex("deadc0de")


@dataclass
class Header:
    version: int
    hw_id: int
    hw_rev: int
    hw_ver_add: int
    # The image is built with `mktplinkfw2 -e`: load address and entry point
    # are stored little-endian, everything else big-endian.
    kernel_la: int
    kernel_ep: int
    fw_length: int
    kernel_ofs: int
    kernel_len: int
    rootfs_ofs: int
    rootfs_len: int


def header(image):
    version = struct.unpack("<I", image[0:4])[0]
    hw_id, hw_rev, hw_ver_add = struct.unpack(">III", image[0x34:0x40])
    kernel_la, kernel_ep = struct.unpack("<II", image[0x68:0x70])
    fw_length, kernel_ofs, kernel_len, rootfs_ofs, rootfs_len = struct.unpack(">5I", image[0x70:0x84])
    return Header(version, hw_id, hw_rev, hw_ver_add, kernel_la, kernel_ep,
                  fw_length, kernel_ofs, kernel_len, rootfs_ofs, rootfs_len)


def align(value, block):
    return (value + block - 1) // block * block


@dataclass
class Kernel:
    compressed: bytes
    # From the LZMA header: the properties byte and the uncompressed size
    # (-1 if unknown).
    lzma_properties: int
    lzma_size: int
    # Bytes of `compressed` the LZMA stream does not use.
    unused: bytes
    # What the bootloader writes to the load address: the kernel binary
    # with the device tree appended.
    image: bytes
    dtb_offset: int

    @property
    def lzma_lc_lp_pb(self):
        p = self.lzma_properties
        return p % 9, p // 9 % 5, p // 45

    @property
    def device_tree(self):
        return fdt.parse(self.image[self.dtb_offset:])


def kernel(image):
    h = header(image)
    compressed = image[h.kernel_ofs:h.kernel_ofs + h.kernel_len]
    properties, _dictionary, size = struct.unpack("<BIq", compressed[:13])
    decompressor = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE)
    data = decompressor.decompress(compressed)
    assert decompressor.eof, "the LZMA stream is truncated"
    return Kernel(compressed, properties, size, decompressor.unused_data,
                  data, fdt.find(data))


def rootfs_data_offset(image, erase_size):
    """Where rootfs_data starts in the firmware partition: the first erase
    block after the squashfs (mtdsplit_squashfs)."""
    return align(squashfs_end(image), erase_size)


def split_partitions(image, firmware_size, erase_size):
    """The partitions the kernel splits the firmware partition into:
    [(name, offset within firmware, size)]."""
    h = header(image)
    assert squashfs_offset(image) == h.rootfs_ofs, "the squashfs is not where the header says"
    data = rootfs_data_offset(image, erase_size)
    return [
        ("kernel", 0, HEADER_SIZE + h.kernel_len),
        ("rootfs", h.rootfs_ofs, firmware_size - h.rootfs_ofs),
        ("rootfs_data", data, firmware_size - data),
    ]
