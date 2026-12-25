"""The facts read from the real router (nix/hardware.nix), as numbers, and
what follows from them for an image."""

from dataclasses import dataclass

import firmware

# MTD flag of a writable partition (include/uapi/mtd/mtd-abi.h).
MTD_WRITEABLE = 0x400


def num(value):
    """A hardware.nix number: an int, or a string in hexadecimal."""
    return int(value, 0) if isinstance(value, str) else value


@dataclass(frozen=True)
class Partition:
    name: str
    # Within the flash chip.
    offset: int
    size: int
    writable: bool


class Hardware:
    def __init__(self, facts):
        self.facts = facts
        flash = facts["flash"]
        self.flash_size = num(flash["size"])
        self.erase_size = num(flash["eraseSize"])
        self.device = flash["device"]
        self.partitions = [
            Partition(p["name"], num(p["offset"]), num(p["size"]), not p["readOnly"])
            for p in flash["partitions"]
        ]
        self.recovery = {k: num(v) for k, v in facts["recovery"].items()}

    def partition(self, name):
        matches = [p for p in self.partitions if p.name == name]
        assert len(matches) == 1, f"no single {name!r} partition in {self.partitions}"
        return matches[0]

    def mtd_table(self, image, erasable=True):
        """The flash partitions the router's kernel makes of a flash
        holding `image` in its firmware partition, in the router's order
        (/sys/class/mtd): the firmware partition is followed by the parts
        the kernel splits it into. On flash that is erased in blocks, the
        kernel forces a part not aligned to them read-only; a RAM-like
        stand-in (`erasable=False`) is written byte by byte, so it does
        not."""
        fw = self.partition("firmware")
        table = []
        for p in self.partitions:
            table.append(p)
            if p.name == "firmware":
                for name, offset, size in firmware.split_partitions(image, fw.size, self.erase_size):
                    offset += fw.offset
                    aligned = offset % self.erase_size == 0 and size % self.erase_size == 0
                    table.append(Partition(name, offset, size, fw.writable and (aligned or not erasable)))
        return table

    def mtdparts(self):
        """The kernel command line partitioning of the flash device the
        way the router's device tree partitions it."""
        parts = ",".join(
            f"{p.size:#x}@{p.offset:#x}({p.name}){'' if p.writable else 'ro'}" for p in self.partitions)
        return f"mtdparts={self.device}:{parts}"
