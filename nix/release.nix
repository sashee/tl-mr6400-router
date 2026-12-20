# Facts about the pinned OpenWrt release. Everything that changes when
# moving to a new OpenWrt version lives here.
{
  version = "25.12.6";

  # The commit of openwrt.git that is built (nix/source-build.nix): the
  # commit tagged v25.12.6. OpenWrt's package feeds keep receiving fixes from
  # the release branch (openwrt-25.12); a newer commit of that branch has
  # them.
  openwrtCommit = "64900e756efa667774214f9c6b17c113222e01f7";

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

  source = {
    # The source tree at openwrtCommit.
    hash = "sha256-BsZuOH7MP3x9W6upca9XV3AI71iVAuWM8hEXe7HZCYM=";
    # The source tarballs each build layer downloads.
    downloadsHashes = {
      toolchain = "sha256-chogShBXD3tKuoVBqGB+Bumw4q1VJI+KW2Z/snDHiH4=";
      router = "sha256-CpGSq2hyUm9+r4cNU87jMcuMS8sR0hnqqfGwG/+JK1Y=";
      qemu = "sha256-MBrfbEMJwAIaeTvPyEch6NBn5az+sExH6lRKd5W+0iM=";
    };
  };
}
