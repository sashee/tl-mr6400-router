# The machines OpenWrt is built for. The OpenWrt source itself is the flake
# input `openwrt` (flake.nix): its commit is pinned in flake.lock, and the
# source tarballs and their hashes come from it (nix/source-build.nix).
{
  # The router.
  router = {
    target = "ramips";
    variant = "mt76x8";
    profile = "tplink_tl-mr6400-v5";
    # IMAGE_SIZE of the profile (target/linux/ramips/image/mt76x8.mk).
    maxImageBytes = 7808 * 1024;
  };

  # The machine the VM tests boot in QEMU: OpenWrt's malta target. Same CPU
  # architecture as the router (mipsel_24kc), different kernel. It has no
  # devices, so no profile.
  qemu = {
    target = "malta";
    variant = "le";
  };
}
