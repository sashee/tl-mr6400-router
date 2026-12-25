# OpenWrt for the TP-Link TL-MR6400 v5

A Nix flake that builds an OpenWrt image for the TL-MR6400 v5 (v5.3
included) with the whole configuration baked in: the newest commit of the
newest OpenWrt release branch (`openwrt-YY.MM`, see `flake.nix`) whose
YY.MM.0 is out, which carries the fixes since its last point release.
Requirements are in
[spec/requirements.md](spec/requirements.md).

- First installation: [docs/install.md](docs/install.md)
- Everyday use: below

## Commands

```sh
nix build .#image                 # router image -> result/*-squashfs-{sysupgrade,tftp-recovery}.bin
nix flake check -L                # build everything and run all tests
nix run .#deploy                  # copy the image to the router and upgrade, keeping the settings
nix run .#set-wifi-password       # set the Wi-Fi password (prompts; or pipe it in)
```

Both `nix run` commands take an optional SSH target, default
`root@192.168.1.1`.

## What the image contains

- **Built from source**: OpenWrt at the commit `flake.lock` pins for the
  flake input `openwrt` (`nix/source-build.nix`), in layers, so that a change
  rebuilds only what depends on it:

  | Layer | Contents | Also rebuilt when | Build time |
  |---|---|---|---|
  | `openwrt-toolchain` | host tools, cross toolchain | OpenWrt commit or nixpkgs change | ~30 min |
  | `openwrt-platform-router`, `openwrt-platform-qemu` | per machine: kernel, packages, an ImageBuilder with all of them | package selection or build options change | ~12 min each |
  | `image`, `qemu-image` | a platform's ImageBuilder run with the package selection and the configuration | the settings, mcp-register or this repository's commit change | ~20 s each |
| `mcp-register` | mcp-register for the router | the dotfiles commit changes (also needs the toolchain) | ~1 min |

  The QEMU machine of the VM tests (`malta`) has the router's CPU, so it
  shares the toolchain, and is built with the router's package and OpenWrt
  kernel options, so that the VM tests run the router's binaries on a
  kernel with the router's features (the `parity` check). Times are
  from a 12-core machine.
- **Source tarballs**: which ones a layer needs, and their hashes, come from
  the OpenWrt source itself. Its `make download` runs with a stand-in for the
  downloader that records the requests (while Nix evaluates the flake); each
  tarball is then fetched from OpenWrt's mirrors, or else upstream, and
  checked against the hash OpenWrt records for it.
- **dropbear** is built with Ed25519, ML-KEM768 and sntrup761, which
  OpenWrt leaves out on small-flash devices.
- **Service sandboxes**: `procd-ujail` and the kernel's mount, PID, IPC and
  UTS namespaces (off by default on small-flash devices) switch on the
  sandboxes OpenWrt defines: hostapd runs as user `network` with only
  network capabilities; ntpd as user `ntp` with only
  clock and port capabilities, in its own filesystem view and PID
  namespace; dnsmasq in its own filesystem view and PID namespace. User and
  network namespaces stay off. Cost: about 27 KiB of flash.
- **mcp-register** (`/usr/bin/mcp-register`), from the newest commit of the
  master branch of [dotfiles](https://github.com/sashee/dotfiles) (flake
  input `dotfiles`, `nix/mcp-register.nix`). Compiled for the router with
  nixpkgs' Rust, including its standard library (the router's CPU has no
  prebuilt one), and linked with OpenWrt's toolchain; optimized for size,
  position-independent, with its error messages. From the laptop:
  `ssh-mcp root@192.168.1.1 -- mcp-register --prefix …` (dotfiles' `ssh-mcp`
  forwards the broker's socket). The router's binary only changes with a new
  image, so after a change to the protocol between mcp-register and the
  broker, deploy a new image.
- **Removed packages**: package manager, PPP, HTTPS client libraries,
  wpa_supplicant (`nix/settings.nix`): the access point runs on
  `hostapd-basic-mbedtls` instead of OpenWrt's default `wpad-basic-mbedtls`
  (hostapd and wpa_supplicant in one program), 128 KiB more free flash. No
  web interface.
- **Configuration**: `nix/settings.nix` holds the values from the spec;
  `nix/router-config.nix` turns them into a uci-defaults script that runs on
  the first boot after every flash or upgrade.
- **Build commit**: `/etc/build-info` holds the full hash of this
  repository's commit the image was built from (`ssh root@192.168.1.1 cat
  /etc/build-info`). A build with uncommitted changes records the last
  commit followed by `-dirty`; a source without git history fails to build.
  Every commit therefore changes the image, including commits that touch
  only documentation. (`/etc/openwrt_release` holds OpenWrt's commit.)

## How the configuration is applied

The script `/etc/uci-defaults/99-router-config` runs once after every flash
and every `sysupgrade`, after OpenWrt generated its defaults and restored
kept settings. It re-applies every managed setting:

- writes `/etc/config/firewall`, `/etc/config/dropbear` and
  `/etc/dropbear/authorized_keys` as a whole;
- sets hostname, time zone, LAN, the LTE interface (QMI), all four Ethernet
  jacks as LAN ports and the Wi-Fi access point.

The only setting carried over from the running router is the **Wi-Fi
password**. Without one, the access point stays off.

So:

- **Upgrade with `nix run .#deploy`** (a plain `sysupgrade`). The password
  survives; manual changes to managed settings are undone.
- After a fresh TFTP install, `sysupgrade -n` or a factory reset, the
  password is gone. Connect a cable to a LAN port and run
  `nix run .#set-wifi-password`.

## Tests

`nix flake check` runs these checks (`nix/tests.nix`):

| Check | What it does |
|---|---|
| `image` | Static checks of the router image: size against the flash limit, the TFTP recovery image (what the bootloader writes is the tested kernel and root filesystem), required and forbidden packages, dropbear's build options and algorithms, installed files, mcp-register being a position-independent executable whose loader and libraries are in the image, the kernel's sandbox features and ujail, and `/etc/build-info` holding the commit. Against what the real router showed (`nix/hardware.nix`, see [below](#checks-against-the-real-router)): what its bootloader reads and starts, the device tree, flash partitions, drivers, kernel features, modules and firmware files, failsafe mode, the settings partition and the upgrade metadata. |
| `firstboot` | Unpacks the **real router image** and runs OpenWrt's own first-boot steps under `proot` + `qemu-mipsel`: board detection from the device tree of the image's kernel, `config_generate`, all uci-defaults. Checks the resulting configuration against the spec, a second boot, that the image's own `sysupgrade -T` accepts it (what `nix run .#deploy` runs first) and refuses it on another board, the Wi-Fi password helper, and an upgrade that restores a backup made by the image's own `sysupgrade -b` (and shows the new image's `/etc/build-info`, not the old system's). |
| `vm` | Boots the image for OpenWrt's QEMU target (`malta`: same CPU architecture and userland binaries, different kernel) in QEMU with three network cards, a second VM as LAN client and two simulated Wi-Fi radios. Tests `/etc/build-info`, SSH (ML-KEM and sntrup761 key exchange, Ed25519, no passwords, unknown keys, LAN only), mcp-register (on the PATH, its error messages, and the laptop's workflow: dotfiles' MCP server and broker on the host, `ssh-mcp` into the VM, both ways of registering a command, calls with and without a terminal), the service sandboxes (every service OpenWrt defines a sandbox for runs in it with the user, capabilities, no-privilege-gain flag and namespaces of its definition; hostapd, ntpd and dnsmasq among them), DNS, the firewall from the LTE side (with a control that opening it makes DNS answer), DHCP/DNS/IPv6/NAT for a LAN client, Wi-Fi (off without password, `nix run .#set-wifi-password`, WPA3 and WPA2 clients, wrong password, country HU) and an upgrade that keeps the Wi-Fi password and the SSH host keys and undoes manual changes. |
| `flash` | Boots the **real router image** from a simulated copy of the router's flash: the QEMU machine's kernel (the router's cannot run in QEMU) with the router's flash code, on a disk that is a flash device partitioned like the router's. The router image's own root filesystem, preinit, settings partition and sysupgrade run on it: the first boot after a TFTP install (partitions as on the router, root filesystem from the flash, the settings file system created), the Wi-Fi password across a reboot, a real `sysupgrade` as `nix run .#deploy` runs it (the kept settings are restored, the rest replaced, the SSH host keys kept), and afterwards the bootloader, its settings and the calibration data are untouched while the firmware partition holds the image. |
| `parity` | Compares the router image with the QEMU image: every package both contain must have the same version and byte-identical files, and so must the programs added outside packages (mcp-register, the Wi-Fi password helper); the router has every kernel module package of the QEMU image except its test tooling; OpenWrt's kernel options (many of which default differently on small-flash targets like the router) are the same; and the kernels must agree on the options the sandboxes and the flash code depend on (namespaces, seccomp; flash partitions, squashfs, JFFS2, overlay), so that the `vm` and `flash` checks test what gets deployed. Not compared, because they differ between targets by design: the kernel and its modules, base-files and `mtd`. |

To run a test outside the sandbox (e.g. while debugging):

```sh
python3 tests/vm/router_test.py $(nix build --print-out-paths .#checks.x86_64-linux.vm.config)
```

### Checks against the real router

`nix/hardware.nix` holds what the router showed (read over SSH on
2026-12-25): its flash partitions, the bootloader's TFTP recovery command,
how the bootloader starts the kernel (from a disassembly of the boot
partition), the kernel command line, the devices its drivers bound to, the
kernel modules and firmware files in use. The `image` check compares a new
image with it, so that an OpenWrt update that would not boot or would lose
a function on the router fails in CI:

- **Bootloader**: it reads only the load address, entry point and kernel
  length from the TP-Link header, all little-endian, although the length is
  stored big-endian: the byte-swapped length must cover the LZMA stream
  (otherwise the router resets in a loop until TFTP recovery). It also needs
  the stream's size in its LZMA header and lc + lp of at most 6, and the
  uncompressed kernel must end below its stack. From the entry point, the
  kernel must reach its entry code and find the appended device tree.
- **Kernel**: the device tree names the router's board, has its flash
  partitions (an upgrade writes the firmware partition; a different table
  would overwrite the bootloader or the calibration data) and enables the
  devices whose drivers are built in or loaded at boot; the reset button
  that enters failsafe mode loads in preinit; the module files are for this
  kernel.

If a new OpenWrt release changes one of these on purpose (a renamed module,
a moved driver), check on the router what replaced it before updating
`nix/hardware.nix`.

### What the tests cannot cover

These need the real router; see the checklist in
[docs/install.md](docs/install.md#after-the-first-boot):

- the router's kernel running: its drivers for the flash chip, switch,
  radio, USB and LTE modem (their presence and configuration are checked by
  `image`; the flash test runs the QEMU kernel)
- the bootloader itself (what it reads from the image is checked by
  `image`)
- the LTE modem and the carrier: QMI is only checked as configuration (the
  VM uses an Ethernet stand-in with DHCP)
- which jack is which switch port, the real radio, LEDs, buttons

## CI

GitHub Actions (`.github/`):

- `ci.yml`: on every push and pull request, runs `checks.yml`. Pull requests
  by the repository owner that pass are merged (rebased) automatically,
  unless they are drafts, were pushed to after CI started, or their base
  branch moved.
- `checks.yml` (reusable): lists the flake's checks and runs each on its own
  runner. Nothing is cached between runs or runners, so every one of them
  builds OpenWrt from source.
- `update-flake.yml`: nightly, moves nixpkgs to the newest stable NixOS
  release and OpenWrt to the newest release branch whose YY.MM.0 is out (or
  each to the newest commit of its current one, see
  `.github/scripts/release-bump.sh`), dotfiles to the newest commit of
  master, commits that, runs the same checks on the commit, and pushes
  exactly that commit to the default branch if they all pass. The commit
  reaches the other jobs as a git bundle (`.github/actions/candidate`), so
  its id stays the same from the checks to the default branch. A release
  switch that fails the checks stalls every update until it is fixed.

Building needs unprivileged user namespaces inside the Nix sandbox (the
OpenWrt build runs in bubblewrap). Ubuntu restricts them with AppArmor; CI
lifts the restriction (`.github/actions/nix`), and on an Ubuntu machine
`sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0` does the same.

## Layout

```
flake.nix
.github/                       CI: workflows, shared Nix setup, release bumps
nix/release.nix                the machines OpenWrt is built for
nix/hardware.nix               what the real router showed, for the tests
nix/settings.nix               router settings from the spec
nix/router-config.nix          settings -> uci-defaults script and files overlay
nix/uci.nix                    UCI rendering helpers
nix/source-build.nix           OpenWrt from source: toolchain, platforms, images
nix/qemu-kernel-patches/       kernel patches for the QEMU machine of the flash test
nix/source-build-host-deps.py  sources the build needs that `make download` skips
nix/source-build-record-download.py  stand-in downloader that records requests
nix/images.nix                 router image and QEMU test image: packages, files
nix/mcp-register.nix           mcp-register for the router; the laptop side for the tests
nix/tests.nix                  test derivations
nix/apps.nix                   deploy and set-wifi-password
tests/                         test programs (Python, standard library only)
```

## Updating OpenWrt

`nix flake update openwrt` moves to the newest commit of the release branch
(the nightly CI job does this, see above); nothing else needs changing.
`nix flake check -L` then rebuilds and tests everything. `nix flake update
dotfiles` does the same for mcp-register.

Once OpenWrt releases the next series (its `vYY.MM.0` tag exists), the
nightly job also switches the `openwrt` input to that series' branch. If the
checks fail on it, nothing is pushed and the nightly updates stall until the
build is fixed on the new series: likely places are `nix/release.nix`, the
build options and host compiler in `nix/source-build.nix` and the package
lists in `nix/settings.nix`. `.github/scripts/release-bump.sh openwrt`
does the switch locally.
