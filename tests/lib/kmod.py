"""Kernel modules in an unpacked root filesystem: their .modinfo, the
built-in list and what loads them at boot."""

import pathlib
import struct


def elf_section(path, wanted):
    """The contents of a section of a 32-bit ELF file (either byte order)."""
    data = pathlib.Path(path).read_bytes()
    assert data[:4] == b"\x7fELF" and data[4] == 1, f"{path} is not a 32-bit ELF file"
    order = "<" if data[5] == 1 else ">"
    shoff, = struct.unpack(order + "I", data[0x20:0x24])
    shentsize, shnum, shstrndx = struct.unpack(order + "HHH", data[0x2E:0x34])

    def section(index):
        name, _, _, _, offset, size = struct.unpack(
            order + "6I", data[shoff + index * shentsize:shoff + index * shentsize + 24])
        return name, offset, size

    _, names_offset, _ = section(shstrndx)
    for index in range(shnum):
        name, offset, size = section(index)
        end = data.index(b"\0", names_offset + name)
        if data[names_offset + name:end].decode() == wanted:
            return data[offset:offset + size]
    return None


def modinfo(path):
    """{key: [values]} from a module's .modinfo section."""
    info = {}
    for entry in (elf_section(path, ".modinfo") or b"").split(b"\0"):
        if b"=" in entry:
            key, value = entry.decode().split("=", 1)
            info.setdefault(key, []).append(value)
    return info


def normalize(name):
    return name.replace("-", "_")


class Modules:
    """The kernel modules of a root filesystem, by (normalized) name."""

    def __init__(self, root):
        root = pathlib.Path(root)
        directories = sorted((root / "lib/modules").iterdir())
        assert len(directories) == 1, f"expected one kernel's modules, got {directories}"
        self.directory = directories[0]
        self.release = self.directory.name
        self.info = {}
        for path in sorted(self.directory.glob("*.ko")):
            info = modinfo(path)
            self.info[normalize(info.get("name", [path.stem])[0])] = info
        builtin = self.directory / "modules.builtin"
        self.builtin = {
            normalize(pathlib.PurePath(line).stem)
            for line in (builtin.read_text().splitlines() if builtin.exists() else [])
            if line.strip()
        }
        self.autoload = self._listed(root / "etc/modules.d")
        self.boot = self._listed(root / "etc/modules-boot.d")

    @staticmethod
    def _listed(directory):
        """Module names in the files of a modules.d directory (first word
        of each line; the rest are parameters)."""
        names = set()
        for path in sorted(directory.glob("*")) if directory.exists() else []:
            for line in path.read_text().splitlines():
                if line.strip() and not line.startswith("#"):
                    names.add(normalize(line.split()[0]))
        return names

    def available(self, name):
        name = normalize(name)
        return name in self.info or name in self.builtin

    def depends(self, name):
        values = self.info.get(normalize(name), {}).get("depends", [""])
        return {normalize(d) for v in values for d in v.split(",") if d}

    def closure(self, names):
        """The modules and everything they depend on."""
        seen, todo = set(), [normalize(n) for n in names]
        while todo:
            name = todo.pop()
            if name not in seen:
                seen.add(name)
                todo.extend(self.depends(name))
        return seen
