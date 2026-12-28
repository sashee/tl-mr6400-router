# First installation

The router's stock firmware cannot install OpenWrt from its web interface
(OpenWrt builds no "factory" image for this model). The first install goes
through the bootloader's TFTP recovery, which needs an Ethernet cable.

You need: a computer with an Ethernet port (or a USB Ethernet adapter), an
Ethernet cable and a TFTP server (`nix shell nixpkgs#tftp-hpa` or any other).

## 1. Back up the stock firmware

Do not install a newer stock firmware first: TP-Link marks 1.10.0 as not
downgradable, and its bootloader has not been checked. The router ran
1.9.0 Build 260108 before the switch (`spec/info.md`).

Download it from the V5.30 page
(<https://www.tp-link.com/hu/support/download/tl-mr6400/v5.30/>) and keep it
somewhere permanent:

```sh
curl -LO 'https://static.tp-link.com/upload/firmware/2026/202602/20260212/TL-MR6400(EU)_5.3_1.9.0_Build_260108.zip'
sha256sum 'TL-MR6400(EU)_5.3_1.9.0_Build_260108.zip'
# 00d4efcfb69ec4f17a46d20172d8bf5a1a8c107397064767a6f86964225ab603
```

## 2. Build the image

```sh
nix build .#image
ls result/*-squashfs-tftp-recovery.bin
```

## 3. Flash over TFTP

The bootloader (U-Boot 1.1.3 of the 1.9.0 firmware) requests
`tp_recovery.bin` from `192.168.0.225`, using `192.168.0.2` itself.

1. Give the computer the static address `192.168.0.225/24` on the Ethernet
   port and connect it to LAN port 1 of the router.
2. Serve the image as `tp_recovery.bin` (TFTP uses port 69, hence `sudo`):
   ```sh
   mkdir -p /tmp/tftp
   install -m 0644 result/*-squashfs-tftp-recovery.bin /tmp/tftp/tp_recovery.bin
   sudo "$(nix build --no-link --print-out-paths nixpkgs#tftp-hpa)/bin/in.tftpd" -L -v -s /tmp/tftp
   ```
3. Power off the router, hold the WPS/RESET button, power it on and keep
   holding until the TFTP server shows the transfer (about 8 seconds).
4. Wait a few minutes. The router reboots into OpenWrt.

## 4. First login

1. Switch the computer back to DHCP. The router is `192.168.1.1` on all four
   Ethernet jacks.
2. Log in with your SSH key: `ssh root@192.168.1.1`. Password logins are
   disabled.
3. Set the Wi-Fi password: `nix run .#set-wifi-password`.

With the power LED lit, the Wi-Fi LED off and the signal LEDs showing the
LTE signal (or signal1 blinking: no network yet), the router is working as
intended: Wi-Fi stays off until a password is set. The Wi-Fi LED lights up
once it is.

## 5. Back up the factory partition

The `factory` partition holds this unit's Wi-Fi calibration data and MAC
addresses. It is not part of any download. OpenWrt does not write to it, but
keep a copy:

```sh
ssh root@192.168.1.1 cat /proc/mtd            # find the "factory" mtdN
ssh root@192.168.1.1 'cat /dev/mtdN' > factory.bin
```

## After the first boot

Things the automated tests cannot check (see the README). Go through them
once on the real router:

- [ ] `ssh -v root@192.168.1.1 true` shows `kex: algorithm: mlkem768x25519-sha256`
- [ ] each of the four Ethernet jacks gives a DHCP lease in `192.168.1.x`
- [ ] LTE connects: `ifstatus wan_4` (the connection's IPv4 interface) shows
      an address; `logread | grep -i qmi`
- [ ] the internet works from a LAN client
- [ ] `cat /tmp/resolv.conf.d/resolv.conf.auto` lists the carrier's DNS servers
- [ ] Wi-Fi: after setting the password, a client connects with WPA3 and an
      older one with WPA2; `iw reg get` shows `country HU`
- [ ] the services run in their sandboxes on the router's own kernel:
      `ps w | grep ujail` lists hostapd and dnsmasq,
      and `logread | grep -i jail` shows no errors
- [ ] the clock is synchronized: `logread -e router-control` shows
      `stepped the clock by` (a minute after a failure, it tries again), and
      `date` is right; `router-control --once --dry-run` succeeds
- [ ] `nix run .#deploy` upgrades and the Wi-Fi password survives
- [ ] `router-control upgrade` says `upgrade: up to date (<commit>)` when
      `cat /etc/build-info` is the newest commit of `main` that has a release,
      and installs that release otherwise (the router reboots)
- [ ] after an upgrade, the bootloader, its settings and the calibration data
      are unchanged: `md5sum /dev/mtd0 /dev/mtd5 /dev/mtd6` shows
      `019be127db504612dc550e0b9b74477f` (boot),
      `ecb99e6ffea7be1e5419350f725da86b` (config) and
      `314fb8150cbb9692e1b6ef05097b5aaf` (factory), as read on 2026-12-25

## Going back to the stock firmware

The stock `.bin` (68 MB) contains a 512 byte header, the 8 MB router flash
image, VPN add-ons and the LTE modem's firmware. TFTP recovery needs only the
router flash part:

```sh
unzip 'TL-MR6400(EU)_5.3_1.9.0_Build_260108.zip'
dd if='TL-MR6400(EU)_5.3_1.9.0_Build_260108/TL-MR6400(EU)v5.3_1.9.0_0.9.1_[260108-rel60787]_up_boot_Release_2026-01-08_17.47.13.bin' \
   of=tp_recovery.bin bs=512 skip=1 count=16000
```

Then flash `tp_recovery.bin` exactly like in step 3.

## Recovery

- **SSH unreachable but the router boots**: OpenWrt failsafe mode. Power the
  router on and press the reset button when an LED starts blinking early in
  the boot. Failsafe runs without DHCP: give the computer `192.168.1.2/24`,
  then `ssh root@192.168.1.1` (no password, the settings are not loaded).
  `mount_root` gives access to the settings; `firstboot` wipes them, after
  which the next boot applies the image's configuration again.
- **Router does not boot**: TFTP recovery (step 3) always works, it is in the
  bootloader.
