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
  | `image`, `qemu-image` | a platform's ImageBuilder run with the package selection and the configuration | the settings, mcp-register, router-control or this repository's commit change | ~20 s each |
  | `mcp-register` | mcp-register for the router | the dotfiles commit changes (also needs the toolchain) | ~1 min |
  | `router-control` | the control program for the router | `control/`, the providers, the upgrade source or nixpkgs change (also needs the toolchain) | ~2 min |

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
  network capabilities; dnsmasq in its own filesystem view and PID
  namespace. User and network namespaces stay off. Cost: about 27 KiB of
  flash.
- **Control program** (`/usr/sbin/router-control`, source in `control/`,
  built by `nix/router-control.nix`): a Rust program procd runs at boot and
  restarts a minute after it exits, without limit. It synchronizes the clock
  (the built-in NTP client and server are off): right after starting, then an
  hour after every successful run, a minute after every failed one. A run
  picks two sets of a DoH server and an NTS server at random from the
  providers in `nix/settings.nix`, no operator twice; per set it resolves the
  NTS server through the set's DoH server, does NTS key establishment and one
  authenticated NTP exchange, and computes the offset. The NTS server's time
  is believed only if it is not before nixpkgs' last commit and every
  certificate seen on the way (DoH and NTS-KE) was valid at that time: the
  handshakes check everything but the time, which the clock being set cannot
  be trusted for. The two offsets must agree within 10 s, and within 2 hours
  of a successful run (the clock counts as synchronized) neither may exceed
  10 s; then the clock is stepped by their median. TLS 1.3 only, X25519MLKEM768
  preferred (rustls with aws-lc-rs), the trusted CAs built in from nixpkgs'
  `cacert`, DoH over HTTP/2 (every provider offers it; HTTP/1.1 would cost
  flash), IPv6 first with Happy Eyeballs (RFC 8305) for TCP and for the NTP
  requests. Compiled like mcp-register (`nix/rust-router.nix`), also without
  unwind tables; about 670 KiB of flash. Its log: `logread -e router-control`.
  To check the providers by hand: `router-control --once --dry-run`. Its other
  options (`--ca`, `--set`) are for the tests; the service passes none.

  It also upgrades the router, once a day when the clock shows 02:16 UTC, and
  at once with `router-control upgrade` over SSH (a time sync first, retried up
  to 10 times, 5 s apart, while it fails). A run
  needs the clock to count as synchronized and 8 MiB of available memory. It
  asks the repository in `nix/settings.nix` (`upgrade`) for the newest commit
  of `main` (git's protocol v2 `ls-refs`, one small POST, not the rate-limited
  API) and does nothing if `/etc/build-info` names that commit. Otherwise it
  downloads the commit's release file `build-<commit>/sysupgrade.bin` (which
  `publish.yml` uploads) to `/tmp/control-script-sysupgrade.bin`, at most
  8 MiB, has `sysupgrade -T` check it, and installs it with `sysupgrade`,
  keeping the settings, as `nix run .#deploy` does. Names are resolved through
  a DoH server chosen at random from the providers, certificates are checked
  against the clock, redirects are followed. Any failure before `sysupgrade`
  aborts the run and deletes the file, and all of that must finish within 10
  minutes. Once started, `sysupgrade` is not interrupted and its file stays:
  the command returns after handing the image to procd, which writes it only
  after stopping every process, and its exit status cannot tell that from a
  refusal (the next run deletes a file nothing installed). Runs never overlap, also across processes (`flock` on
  `/tmp/control-script-sysupgrade.lock`; the time sync has its own lock). So
  a build that is not on `main` (a `-dirty` deploy, an unpushed commit) is
  replaced at the next run. There is no rollback: an image that boots without
  a working upgrade or network, or a power cut while the flash is written,
  needs a TFTP install (`docs/install.md`).

  It drives the three signal LEDs too: right after starting and then a minute
  after every run, it asks the modem with `uqmi` (`-t 5000`) whether it is
  registered and, if so, for the RSRP. Below -110 dBm no LED is on, from -110
  one, from -100 two, from -90 all three. Not registered, any error (no RSRP:
  a 3G fallback reports none) or a run over 30 s (its uqmi is killed) show the
  warning: signal1 blinks (500 ms on, 500 ms off), the others are off. uqmi's
  output is read without a JSON library and need not be UTF-8 (the network's
  name comes as the modem sends it). Only changes are logged.
- **mcp-register** (`/usr/bin/mcp-register`), from the newest commit of the
  master branch of [dotfiles](https://github.com/sashee/dotfiles) (flake
  input `dotfiles`, `nix/mcp-register.nix`). Compiled for the router with
  nixpkgs' Rust, including its standard library (the router's CPU has no
  prebuilt one), and linked with OpenWrt's toolchain; optimized for size,
  position-independent, with its error messages. From the laptop:
  `ssh-mcp root@192.168.1.1 -- mcp-register --prefix …` (dotfiles' `ssh-mcp`
  forwards the broker's socket). The router's binary only changes with a new
  image, so after a change to the protocol between mcp-register and the
  broker, deploy a new image. In an interactive SSH session, the up arrow
  brings `mcp-register --prefix sh -c`: `/etc/profile.d/zz_history-seed.sh`
  adds it to the shell history at every login if it is not there (OpenWrt
  keeps the history in `/tmp`, which every boot empties).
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
  jacks as LAN ports, the Wi-Fi access point (its interface pinned to
  `phy0-ap0`) and the Wi-Fi LED: on while that interface is up (the kernel's
  `netdev` trigger in link mode), off while Wi-Fi is off. The signal LEDs
  belong to the control program.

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
| `image` | Static checks of the router image: size against the flash limit, the TFTP recovery image (what the bootloader writes is the tested kernel and root filesystem), required and forbidden packages, dropbear's build options and algorithms, installed files, mcp-register and router-control being position-independent executables whose loader and libraries are in the image, router-control's service (no test options, restarted a minute after it exits, started at boot), the kernel's sandbox features and ujail, and `/etc/build-info` holding the commit. Against what the real router showed (`nix/hardware.nix`, see [below](#checks-against-the-real-router)): what its bootloader reads and starts, the device tree, flash partitions, drivers, kernel features, modules and firmware files, failsafe mode, the settings partition and the upgrade metadata. |
| `firstboot` | Unpacks the **real router image** and runs OpenWrt's own first-boot steps under `proot` + `qemu-mipsel`: board detection from the device tree of the image's kernel, `config_generate`, all uci-defaults. Checks the resulting configuration against the spec (the built-in NTP off and the Wi-Fi LED among it), that the image's own LED script sets the Wi-Fi LED to follow the access point's interface and leaves the signal LEDs alone (on LED files standing in for the kernel's), that router-control starts and keeps its messages, a second boot, that the image's own `sysupgrade -T` accepts it (what `nix run .#deploy` runs first) and refuses it on another board, the Wi-Fi password helper, and an upgrade that restores a backup made by the image's own `sysupgrade -b` (and shows the new image's `/etc/build-info`, not the old system's). |
| `vm` | Boots the image for OpenWrt's QEMU target (`malta`: same CPU architecture and userland binaries, different kernel) in QEMU with three network cards, a second VM as LAN client and two simulated Wi-Fi radios. Tests `/etc/build-info`, SSH (ML-KEM and sntrup761 key exchange, Ed25519, no passwords, unknown keys, LAN only), mcp-register (on the PATH, its error messages, and the laptop's workflow: dotfiles' MCP server and broker on the host, `ssh-mcp` into the VM, both ways of registering a command, calls with and without a terminal), the service sandboxes (every service OpenWrt defines a sandbox for runs in it with the user, capabilities, no-privilege-gain flag and namespaces of its definition; hostapd and dnsmasq among them), the built-in NTP off and router-control running, DNS, the firewall from the LTE side (with a control that opening it makes DNS answer), DHCP/DNS/IPv6/NAT for a LAN client, Wi-Fi (off without password, `nix run .#set-wifi-password`, the access point on the pinned interface name, WPA3 and WPA2 clients, wrong password, country HU) and an upgrade that keeps the Wi-Fi password and the SSH host keys and undoes manual changes. |
| `flash` | Boots the **real router image** from a simulated copy of the router's flash: the QEMU machine's kernel (the router's cannot run in QEMU) with the router's flash code, on a disk that is a flash device partitioned like the router's. The router image's own root filesystem, preinit, settings partition and sysupgrade run on it: the first boot after a TFTP install (partitions as on the router, root filesystem from the flash, the settings file system created), the Wi-Fi password across a reboot, a real `sysupgrade` as `nix run .#deploy` runs it (the kept settings are restored, the rest replaced, the SSH host keys kept), then the same through router-control's upgrade: `router-control upgrade` syncs the time with the impersonated providers and installs the image as the release of a newer commit of the impersonated repository (`tests/internet`; the QEMU image's network card driver is loaded by hand), and the system boots with the settings again; afterwards the bootloader, its settings and the calibration data are untouched while the firmware partition holds the image. |
| `control` | router-control's unit tests (`cargo test`), on the build machine and compiled for the router's CPU under `qemu-mipsel` (which found a clock library that misread the 32-bit MIPS clock): DNS, NTS-KE and NTP codecs with their malformed cases, the offset formula, the decision (agreement, the synchronized limit, the median), the choice of sets, the schedules (in virtual time: the time sync's, and the daily upgrade at 02:16 UTC, also with the clock stepped), Happy Eyeballs (ordering, staggered attempts, addresses that arrive later), the deferred certificate checks against generated certificates, TLS (post-quantum key exchange, no second ClientHello for X25519-only servers, TLS 1.3 only, no resumption, the time checked outside the time sync), the built-in CAs, providers and upgrade source, the git ls-refs codec, URLs and redirects, the locks, the status LEDs (the RSRP's steps, uqmi's output with repeated keys, non-UTF-8 text and errors, the uqmi command line, a killed uqmi, the LED files, the schedule, the 30 s limit and logging only changes, in virtual time), and every step and failure of the upgrade (with its network and sysupgrade faked: up to date, not synchronized, locked, too little memory, a file left behind or in the way, too large, refused by `sysupgrade -T`, the 10 minute limit, which `sysupgrade` itself is not under). |
| `timesync` | Boots the QEMU image and runs its router-control against the impersonated internet (`tests/internet`): the real, built-in provider list and upgrade source, with every DoH server's real addresses, some NTS servers and the repository host bound in a network namespace of the test (QEMU's user network carries the router's IPv4 and IPv6, TCP and UDP there), DoH over HTTP/2 (`doh_server.py`), NTS (chrony) and the repository and its file host over HTTP/2 (`github_server.py`) with certificates of a test CA. Tests that the impersonators are refused without the test CA; the upgrade asking nothing without a synchronized clock, doing nothing when the router runs the newest commit (one `ls-refs` with the protocol's headers, the name resolved through one DoH server), failing when the commit has no release yet, following the redirect to the file host (without logging its signed query) and leaving the decision to `sysupgrade -T` (which refuses every image on the QEMU machine), refusing files over 8 MiB (announced or not), a truncated file and an expired certificate, deleting its file every time, and upgrades and time syncs not overlapping across processes; pinned sets resolving through their own DoH server with TLS 1.3, X25519MLKEM768 and HTTP/2; failure on an expired NTS or DoH certificate (accepted by the handshake, refused at the reported time), an untrusted CA, TLS 1.2, no HTTP/2, offsets 30 s apart, a reported time before the floor, a set taking over a minute; the retry of a refused HTTP/2 stream; an NTS redirect; the service stepping a clock 25 years off, stepping again after a restart (not synchronized), retrying a minute after a failure, and procd restarting it a minute after it was killed. The router's WAN has IPv4 only, like the carrier's (QEMU's user network does not deliver the guest's IPv6 TCP data); IPv6 preferred, and IPv4 used within a fraction of a second when IPv6 TCP or NTP gets no answer, are tested with router-control built for the build machine, in the same namespace. |
| `parity` | Compares the router image with the QEMU image: every package both contain must have the same version and byte-identical files, and so must the programs added outside packages (mcp-register, router-control and its init script, the Wi-Fi password helper); the router has every kernel module package of the QEMU image except its test tooling; OpenWrt's kernel options (many of which default differently on small-flash targets like the router) are the same; and the kernels must agree on the options the sandboxes and the flash code depend on (namespaces, seccomp; flash partitions, squashfs, JFFS2, overlay), so that the `vm` and `flash` checks test what gets deployed. Not compared, because they differ between targets by design: the kernel and its modules, base-files and `mtd`. |

To run a test outside the sandbox (e.g. while debugging):

```sh
python3 tests/vm/router_test.py $(nix build --print-out-paths .#checks.x86_64-linux.vm.config)
```

The timesync and flash tests need unprivileged user namespaces (they create
their own network namespace). The control program's unit tests: `nix build
.#checks.x86_64-linux.control -L`.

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

- `ci.yml`: on every push and pull request, runs `checks.yml` (on a pull
  request, its head commit). Pull requests by the repository owner that pass
  are merged automatically by fast-forwarding the base branch to the tested
  commit, so its id stays the same from the checks to the default branch.
  Skipped for drafts and pull requests pushed to after CI started; a pull
  request that is not on top of the base branch (it was behind, or the base
  moved during the run) fails and needs a rebase.
- `checks.yml` (reusable): lists the flake's checks and runs each on its own
  runner. Nothing is cached between runs or runners, so every one of them
  builds OpenWrt from source. The `image` check's runner also uploads the
  router image it built (artifact `router-image`).
- `publish.yml` (reusable): releases that image as `build-<commit>` once the
  commit is on the default branch. The release holds only the sysupgrade
  image, named `sysupgrade.bin`; build the TFTP recovery image yourself
  (`docs/install.md`). `ci.yml` calls it for your own pushes to
  the default branch and manual runs on it (and for automerge's commit), and
  `update-flake.yml` for the commit it pushed. It skips a commit that already
  has a release, runs one at a time, and refuses an image whose
  `/etc/build-info` names another commit. Releases are never deleted.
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
nix/mt76-patches/              Wi-Fi driver fixes from upstream mt76 for the router
nix/source-build-host-deps.py  sources the build needs that `make download` skips
nix/source-build-record-download.py  stand-in downloader that records requests
nix/images.nix                 router image and QEMU test image: packages, files
nix/rust-router.nix            Rust programs for the router: cross build, unit tests on its CPU
nix/mcp-register.nix           mcp-register for the router; the laptop side for the tests
nix/router-control.nix         the control program: build, unit tests, service files
nix/tests.nix                  test derivations
nix/apps.nix                   deploy and set-wifi-password
control/                       the control program (Rust)
tests/                         test programs (Python, standard library only; the
                               impersonated internet of the timesync and flash tests,
                               tests/internet, also uses h2)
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
