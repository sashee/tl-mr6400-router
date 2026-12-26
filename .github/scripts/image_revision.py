"""Print the commit a router image records in /etc/build-info
(nix/images.nix), for the publish workflow to compare with the commit it
releases the image as.

Usage: image_revision.py SYSUPGRADE_IMAGE UNSQUASHFS
"""

import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "tests" / "lib"))

from rootfs import extract_rootfs  # noqa: E402

image, unsquashfs = sys.argv[1:]
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    root = extract_rootfs(image, pathlib.Path(tmp) / "root", unsquashfs)
    sys.stdout.write((root / "etc" / "build-info").read_text())
