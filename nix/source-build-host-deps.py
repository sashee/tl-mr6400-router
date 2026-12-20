"""Package directories the build compiles that `make download` skips.

`make download` fetches the sources of the selected packages only. The build
also compiles packages that are only build dependencies: host builds (lua
for apk's host build, for example) and libraries other packages link against
(libmd for ucode). This walks the dependency graph in tmp/.packagedeps from
the selected packages, expanding the `$(if $(CONFIG_...),then,else)`
conditions against .config, and prints the directories of the reachable
packages that get compiled although they are not selected.

Usage: source-build-host-deps.py OPENWRT_DIR (used by nix/source-build.nix)
"""

import pathlib
import re
import sys

root = pathlib.Path(sys.argv[1])
values = dict(re.findall(r"^(CONFIG_\S+?)=(.*)$", (root / ".config").read_text(), re.M))


def closing(text, start):
    """Index of the parenthesis that closes the one opened before start."""
    depth = 1
    for i in range(start, len(text)):
        depth += {"(": 1, ")": -1}.get(text[i], 0)
        if depth == 0:
            return i
    raise ValueError(f"unbalanced: {text!r}")


def split_args(text):
    """Split at top-level commas."""
    args, depth, current = [], 0, ""
    for char in text:
        depth += {"(": 1, ")": -1}.get(char, 0)
        if char == "," and depth == 0:
            args.append(current)
            current = ""
        else:
            current += char
    return args + [current]


def expand(text):
    """Expand $(if ...) and $(CONFIG_...) the way make would."""
    out, i = "", 0
    while (start := text.find("$(", i)) >= 0:
        end = closing(text, start + 2)
        inner = text[start + 2:end]
        if inner.startswith("if "):
            cond, then, *rest = split_args(inner[3:])
            out += text[i:start] + expand(then if expand(cond).strip() else "".join(rest))
        elif inner.startswith("CONFIG_"):
            out += text[i:start] + values.get(inner, "")
        else:
            out += text[i:end + 1]
        i = end + 1
    return out + text[i:]


selected = {"kernel/linux"}
edges = {}
for line in (root / "tmp/.packagedeps").read_text().splitlines():
    if m := re.match(r"package-\$\((CONFIG_PACKAGE_\S+)\) \+= (\S+)$", line):
        if values.get(m.group(1)) in ("y", "m"):
            selected.add(m.group(2))
    elif m := re.match(r"\$\(curdir\)/(\S+)/compile \+= (.*)$", line):
        targets = re.findall(r"\$\(curdir\)/(\S+?)/compile", expand(m.group(2)))
        edges.setdefault(m.group(1), set()).update(targets)

# The package manager's host build, which package/Makefile adds to every
# build to assemble the root filesystem.
infrastructure = "system/apk/host" if values.get("CONFIG_USE_APK") == "y" else "system/opkg/host"

seen, todo = set(), [*selected, infrastructure]
while todo:
    node = todo.pop()
    if node not in seen:
        seen.add(node)
        todo.extend(edges.get(node, ()))


def compiled_unselected(node):
    """Whether make compiles the node even if none of its packages is
    selected: host builds always, target builds when they install into the
    staging directory (Build/InstallDev, which include/cmake.mk defines too;
    see include/package.mk)."""
    if node.endswith("/host"):
        return True
    makefile = root / "package" / node / "Makefile"
    text = makefile.read_text() if makefile.exists() else ""
    return "Build/InstallDev" in text or "$(INCLUDE_DIR)/cmake.mk" in text


dirs = {n.removesuffix("/host") for n in seen if compiled_unselected(n)}
print("\n".join(sorted(dirs - selected)))
