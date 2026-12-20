#!/usr/bin/env python3
"""Stand-in for OpenWrt's scripts/download.pl that downloads nothing.

It appends what it is asked for, as one JSON object per line, to the file
named by $OPENWRT_DOWNLOAD_LIST, and leaves an empty file in place of the
download. nix/source-build.nix runs `make download` with it to learn which
source tarballs a configuration needs, with the hashes OpenWrt records for
them, and then fetches each of those itself.

Usage (as download.pl): download.pl TARGET_DIR FILE HASH [URL_FILE] [URL...]
URL_FILE is the name on the server when it differs from FILE; it is left out
or empty when the next argument is a URL.
"""

import json
import os
import pathlib
import sys

target, file, file_hash, *rest = sys.argv[1:]
url_file = rest.pop(0) if rest and "://" not in rest[0] else ""
entry = {"file": file, "hash": file_hash, "urlFile": url_file or file, "urls": rest}
with open(os.environ["OPENWRT_DOWNLOAD_LIST"], "a") as log:
    log.write(json.dumps(entry) + "\n")
pathlib.Path(target).mkdir(parents=True, exist_ok=True)
(pathlib.Path(target) / file).touch()
