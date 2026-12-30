# What the real router showed, for the tests that check a new image against
# the hardware (tests/image, tests/flash, tests/firstboot). Read on
# 2026-12-25 from the TL-MR6400 v5.3 running image 2264085 (OpenWrt
# 446ac3d): /sys/class/mtd, /proc/cmdline, dmesg, lsmod, /lib/firmware, and
# the bootloader in the boot partition.
#
# Addresses and sizes are strings in hexadecimal (Nix has no hex numbers),
# as the kernel and the bootloader print them.
{
  board = {
    # The first device tree `compatible` (board_name) and `model`.
    compatible = "tplink,tl-mr6400-v5";
    model = "TP-Link TL-MR6400 v5";
  };

  # The SPI NOR flash chip and its partitions (/sys/class/mtd). The
  # bootloader (boot), its settings (config) and this unit's Wi-Fi
  # calibration and MAC addresses (factory, in no download) are outside the
  # firmware partition; nothing but TFTP recovery's bootloader may write
  # there, and an upgrade writes only the firmware partition.
  #
  # The kernel splits the firmware partition with the TP-Link header in
  # front of the kernel. For image 2264085 the router showed (name, offset
  # in the firmware partition, size): kernel 0x0 0x1e17ce, rootfs 0x1e17d0
  # 0x5be830, rootfs_data 0x4f0000 0x2b0000; only rootfs_data writable.
  flash = {
    size = "0x800000";
    eraseSize = "0x10000";
    # The flash device's name (/proc/mtd, `mtdparts=`).
    device = "spi0.0";
    partitions = [
      { name = "boot"; offset = "0x0"; size = "0x20000"; readOnly = true; }
      { name = "firmware"; offset = "0x20000"; size = "0x7a0000"; readOnly = false; compatible = "tplink,firmware"; }
      { name = "config"; offset = "0x7c0000"; size = "0x10000"; readOnly = true; }
      { name = "factory"; offset = "0x7d0000"; size = "0x30000"; readOnly = true; }
    ];
  };

  # The bootloader's TFTP recovery: U-Boot 1.1.3 (Jan 8 2026) runs
  # `tftp 0x80060000 tp_recovery.bin;erase tplink 0x20000 0x7a0000;cp.b 0x80080000 0x20000 0x7a0000`:
  # it skips the first 0x20000 bytes of the file and writes the next
  # 0x7a0000 to the firmware partition.
  recovery = {
    fileOffset = "0x20000";
    length = "0x7a0000";
    flashOffset = "0x20000";
  };

  # How the bootloader starts the kernel, from its disassembly (boot
  # partition, md5 019be127db504612dc550e0b9b74477f):
  # - On every boot it decompresses the LZMA data at flash 0x20200
  #   (firmware partition + 0x200; the header's kernel offset is not read)
  #   to the header's load address and calls its entry point. Of the
  #   header it reads only these two and the kernel length, all three as
  #   little-endian, although mktplinkfw2 writes the length big-endian:
  #   the byte-swapped length is the decoder's input limit.
  # - No checksum, hardware id or version is checked at boot.
  # - If decompression fails it prints "LZMA ERROR", resets and tries
  #   again: a boot loop that only TFTP recovery ends.
  boot = {
    # The TP-Link firmware header (OpenWrt's mktplinkfw2, version 3) at the
    # start of the firmware partition; the kernel's partition parser
    # (mtdsplit_tplink) reads its kernel length and root filesystem
    # offset.
    header = {
      version = 3;
      hwId = "0x64000005";
      hwRev = "0x5";
      hwVerAdd = "0x5";
    };
    loadAddress = "0x80000000";
    entryPoint = "0x80000000";
    # The decoder (LZMA SDK 4.x style) needs the uncompressed size in the
    # LZMA header, and allocates 2 * (0x736 + (0x300 << (lc + lp))) bytes
    # from its 256 KiB heap: lc + lp up to 6 fits. The dictionary size is
    # not read.
    lzmaMaxLcPlusLp = 6;
    # U-Boot's stack begins at 0x83F53F98 (64 MiB of RAM; U-Boot and its
    # heap above it) and grows down while it decompresses: the
    # uncompressed kernel must end below it, with room for the stack.
    maxKernelEnd = "0x83f50000";
  };

  # /proc/cmdline: the device tree's bootargs, then the kernel's built-in
  # command line.
  cmdline = {
    bootargs = "console=ttyS0,115200";
    builtin = "rootfstype=squashfs,jffs2";
  };

  # The devices the router's drivers bound to (dmesg), with the device tree
  # node, its compatible, and the driver: built into the kernel (option)
  # or a module loaded at boot.
  devices = [
    { what = "serial console"; node = "/palmbus@10000000/uart0@c00"; compatible = "ns16550a"; option = "SERIAL_OF_PLATFORM"; }
    { what = "SPI controller of the flash"; node = "/palmbus@10000000/spi@b00"; compatible = "ralink,mt7621-spi"; option = "SPI_MT7621"; }
    { what = "flash chip"; node = "/palmbus@10000000/spi@b00/flash@0"; compatible = "jedec,spi-nor"; option = "MTD_SPI_NOR"; }
    { what = "GPIO (buttons, LEDs)"; node = "/palmbus@10000000/gpio@600"; compatible = "mediatek,mt7621-gpio"; option = "GPIO_MT7621"; }
    { what = "Ethernet"; node = "/ethernet@10100000"; compatible = "ralink,rt5350-eth"; option = "NET_RALINK_RT3050"; }
    { what = "Ethernet switch (the four jacks)"; node = "/esw@10110000"; compatible = "ralink,rt3050-esw"; option = "NET_RALINK_ESW_RT3050"; }
    { what = "USB PHY (LTE modem)"; node = "/usbphy@10120000"; compatible = "mediatek,mt7628-usbphy"; option = "PHY_RALINK_USB"; }
    { what = "USB 2.0 host (LTE modem)"; node = "/ehci@101c0000"; compatible = "generic-ehci"; module = "ehci-platform"; }
    { what = "USB 1.1 host"; node = "/ohci@101c1000"; compatible = "generic-ohci"; module = "ohci-platform"; }
    { what = "Wi-Fi"; node = "/wmac@10300000"; compatible = "mediatek,mt7628-wmac"; module = "mt7603e"; }
    { what = "reset button (failsafe mode)"; node = "/keys"; compatible = "gpio-keys"; module = "gpio-button-hotplug"; }
    { what = "LEDs"; node = "/leds"; compatible = "gpio-leds"; module = "leds-gpio"; }
  ];

  # Kernel features the router boots with, built into the kernel.
  kernelOptions = {
    "starting from the bootloader (raw binary, appended device tree)" =
      [ "BOOT_RAW" "MIPS_RAW_APPENDED_DTB" "MIPS_CMDLINE_FROM_DTB" "CMDLINE_BOOL" ];
    "flash partitions and root device" =
      [ "MTD_OF_PARTS" "MTD_SPLIT_TPLINK_FW" "MTD_SPLIT_SQUASHFS_ROOT" "MTD_ROOTFS_ROOT_DEV" "MTD_BLOCK" ];
    "root filesystem and settings" =
      [ "SQUASHFS" "SQUASHFS_XZ" "JFFS2_FS" "OVERLAY_FS" "TMPFS" ];
    "LAN" =
      [ "SWCONFIG" "VLAN_8021Q" "BRIDGE" "PACKET" "UNIX" "INET" "IPV6" ];
  };

  # Kernel modules the router's functions use (lsmod). Each is a module
  # that loads at boot, or built into the kernel.
  modules = {
    "Wi-Fi" = [ "mt7603e" "mt76" "mac80211" "cfg80211" ];
    "LTE modem (QMI)" = [ "qmi_wwan" "cdc_wdm" "usbnet" ];
    "LTE modem (serial ports)" = [ "option" "usb_wwan" "usbserial" ];
    "USB" = [ "usbcore" "ehci_hcd" "ehci_platform" "ohci_hcd" "ohci_platform" ];
    "firewall" = [ "nf_tables" "nf_conntrack" "nf_nat" "nft_ct" "nft_chain_nat" "nft_masq" "nft_reject_inet" "nft_fib_inet" ];
    "firewall (flow offloading)" = [ "nf_flow_table" "nf_flow_table_inet" "nft_flow_offload" ];
    "buttons and LEDs" = [ "gpio_button_hotplug" "leds_gpio" ];
  };
  # Loaded in preinit, before the settings: the reset button's driver, so
  # that pressing it during boot enters failsafe mode.
  bootModules = [ "gpio_button_hotplug" ];

  # Files the drivers load (/lib/firmware): the radio's firmware and the
  # regulatory database (country HU).
  firmwareFiles = [ "mt7628_e1.bin" "mt7628_e2.bin" "regulatory.db" ];

  # Smallest settings partition (rootfs_data) an image may leave. The
  # settings used 232 KiB on the router; JFFS2 keeps about five erase
  # blocks in reserve for garbage collection; sysupgrade writes the kept
  # settings there.
  minSettingsBytes = "0x100000";

  # What `sysupgrade -T` on the router compares an image's metadata with:
  # the router's board.json has no compat_version, which counts as 1.0.
  compatVersion = "1.0";
}
