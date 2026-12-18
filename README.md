# OpenWrt for the TP-Link TL-MR6400 v5

A Nix flake that builds an OpenWrt 25.12.6 image for the TL-MR6400 v5 (v5.3
included) with the whole configuration baked in. Requirements are in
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

- **Image builder**: the official OpenWrt ImageBuilder via
  [nix-openwrt-imagebuilder](https://github.com/astro/nix-openwrt-imagebuilder);
  all packages are the official binaries, except `dropbear`.
- **dropbear** is rebuilt with the official OpenWrt SDK (`nix/dropbear.nix`).
  OpenWrt's build for small-flash devices lacks Ed25519 keys and post-quantum
  key exchange; the rebuild enables Ed25519, ML-KEM768 and sntrup761 and is
  otherwise the same package.
- **Removed packages**: package manager, PPP, HTTPS client libraries
  (`nix/settings.nix`). No web interface.
- **Configuration**: `nix/settings.nix` holds the values from the spec;
  `nix/router-config.nix` turns them into a uci-defaults script that runs on
  the first boot after every flash or upgrade.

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

`nix flake check` runs three layers (`nix/tests.nix`):

| Check | What it does |
|---|---|
| `image` | Static checks of the router image: size against the flash limit, required and forbidden packages (the image builder ignores failed package installs), the rebuilt dropbear and its algorithms, installed files. |
| `firstboot` | Unpacks the **real router image** and runs OpenWrt's own first-boot steps for `tplink,tl-mr6400-v5` under `proot` + `qemu-mipsel`: board detection, `config_generate`, all uci-defaults. Checks the resulting configuration against the spec, a second boot, the Wi-Fi password helper, and an upgrade that restores a backup made by the image's own `sysupgrade -b`. |
| `vm` | Boots the image built for OpenWrt's QEMU target (`malta`: same CPU architecture and packages, different kernel) in QEMU with three network cards, a second VM as LAN client and two simulated Wi-Fi radios. Tests SSH (ML-KEM and sntrup761 key exchange, Ed25519, no passwords, unknown keys, LAN only), DNS, the firewall from the LTE side, DHCP/DNS/IPv6/NAT for a LAN client, Wi-Fi (off without password, `nix run .#set-wifi-password`, WPA3 and WPA2 clients, wrong password, country HU) and an upgrade that keeps the Wi-Fi password and undoes manual changes. |

To run a test outside the sandbox (e.g. while debugging):

```sh
python3 tests/vm/router_test.py $(nix build --print-out-paths .#checks.x86_64-linux.vm.config)
```

### What the tests cannot cover

These need the real router; see the checklist in
[docs/install.md](docs/install.md#after-the-first-boot):

- TFTP installation, the flash layout, `sysupgrade` on the real flash
- the LTE modem and the carrier (the VM uses an Ethernet stand-in)
- the MT7628 switch (which jack is which port), the real radio, LEDs,
  buttons
- kernel differences between the router and QEMU (for example, the router's
  kernel has no namespaces)

## Layout

```
flake.nix
nix/release.nix        pinned OpenWrt release: versions, URLs, hashes
nix/settings.nix       router settings from the spec
nix/router-config.nix  settings -> uci-defaults script and files overlay
nix/uci.nix            UCI rendering helpers
nix/dropbear.nix       dropbear rebuilt with the OpenWrt SDK
nix/openwrt.nix        ImageBuilder wrapper (adds the QEMU malta target)
nix/images.nix         router image and QEMU test image
nix/tests.nix          test derivations
nix/apps.nix           deploy and set-wifi-password
tests/                 test programs (Python, standard library only)
```

## Updating OpenWrt

1. Update `nix/release.nix`: version, the commit of the SDK's base feed
   (`feeds.conf.default` in the SDK), SDK and dropbear hashes, malta hashes
   and default packages.
2. `nix flake update openwrt-imagebuilder` for the new package hashes.
3. `nix flake check -L`.
