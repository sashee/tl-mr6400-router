"""A reader for flattened device trees (the .dtb format)."""

import struct
from dataclasses import dataclass, field

MAGIC = 0xD00DFEED
BEGIN_NODE, END_NODE, PROP, NOP, END = 1, 2, 3, 4, 9


@dataclass
class Node:
    name: str
    props: dict = field(default_factory=dict)
    children: list = field(default_factory=list)

    def child(self, name):
        """The child with this name, with or without its unit address."""
        matches = [c for c in self.children if c.name == name or c.name.split("@")[0] == name]
        assert len(matches) == 1, f"expected one child {name!r} of {self.name!r}, got {len(matches)}"
        return matches[0]

    def strings(self, prop):
        """A string list property ("a\\0b\\0")."""
        value = self.props.get(prop)
        return [] if value is None else value.rstrip(b"\0").decode().split("\0")

    def string(self, prop):
        strings = self.strings(prop)
        return strings[0] if strings else None

    def cells(self, prop):
        """A property of 32-bit big-endian cells."""
        value = self.props.get(prop, b"")
        return list(struct.unpack(f">{len(value) // 4}I", value))

    def enabled(self):
        return self.string("status") in (None, "okay", "ok")

    def walk(self, path=""):
        """(path, node) for this node and all its descendants."""
        here = f"{path}/{self.name}" if self.name else "/"
        yield here, self
        for c in self.children:
            yield from c.walk(here.rstrip("/"))

    def with_compatible(self, compatible):
        return [(p, n) for p, n in self.walk() if compatible in n.strings("compatible")]


def find(blob):
    """Offset of the device tree that ends exactly at the end of blob (one
    appended to a kernel)."""
    offset = blob.rfind(struct.pack(">I", MAGIC))
    while offset >= 0:
        if offset + struct.unpack(">I", blob[offset + 4:offset + 8])[0] == len(blob):
            return offset
        offset = blob.rfind(struct.pack(">I", MAGIC), 0, offset)
    raise ValueError("no device tree at the end of the data")


def parse(blob):
    """Parse a .dtb into its root Node."""
    magic, total, off_struct, off_strings = struct.unpack(">IIII", blob[:16])
    assert magic == MAGIC, "not a device tree"
    assert total <= len(blob), "device tree is truncated"

    def name_at(offset):
        start = off_strings + offset
        return blob[start:blob.index(b"\0", start)].decode()

    stack, root, pos = [], None, off_struct
    while True:
        token = struct.unpack(">I", blob[pos:pos + 4])[0]
        pos += 4
        if token == BEGIN_NODE:
            end = blob.index(b"\0", pos)
            node = Node(blob[pos:end].decode())
            pos = (end + 4) & ~3
            if stack:
                stack[-1].children.append(node)
            else:
                root = node
            stack.append(node)
        elif token == END_NODE:
            stack.pop()
        elif token == PROP:
            length, name_offset = struct.unpack(">II", blob[pos:pos + 8])
            pos += 8
            stack[-1].props[name_at(name_offset)] = blob[pos:pos + length]
            pos = (pos + length + 3) & ~3
        elif token == NOP:
            continue
        elif token == END:
            assert not stack, "device tree ends inside a node"
            return root
        else:
            raise ValueError(f"bad device tree token {token} at {pos - 4}")
