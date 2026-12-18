# Facts about the pinned OpenWrt release. Everything that changes when
# moving to a new OpenWrt version lives here.
rec {
  version = "25.12.6";

  # Commit of openwrt.git the release was built from (the SDK's base feed).
  # The dropbear package recipe is taken from this commit so that the
  # rebuilt binary matches the official package exactly, apart from the
  # options we enable.
  openwrtCommit = "64900e756efa667774214f9c6b17c113222e01f7";

  downloads = "https://downloads.openwrt.org/releases/${version}/targets";

  # The router.
  router = {
    target = "ramips";
    variant = "mt76x8";
    profile = "tplink_tl-mr6400-v5";
    # IMAGE_SIZE of the profile (target/linux/ramips/image/mt76x8.mk).
    maxImageBytes = 7808 * 1024;
  };

  # QEMU stand-in used by the VM tests. Same CPU architecture
  # (mipsel_24kc) and the same userland packages as the router, but a
  # different kernel. nix-openwrt-imagebuilder has no hashes for it because
  # the target publishes no profiles.json, so they are pinned here.
  malta = rec {
    target = "malta";
    variant = "le";
    baseUrl = "${downloads}/malta/le/";
    sha256sums = {
      url = "${baseUrl}sha256sums";
      name = "malta_le-sha256sums";
      hash = "sha256-l9aWT+JFv6jA7yro8aN1DicvMIfopFXZ1IIR2xNYk4w=";
    };
    imagebuilder = {
      filename = "openwrt-imagebuilder-${version}-malta-le.Linux-x86_64.tar.zst";
      sha256 = "399312bea0dcb7d2efbfd8ef2fde2f312a7ffbc43ac5bfdb2d7adb21a323c767";
    };
    linuxKernel = {
      version = "6.12.112";
      release = "1";
      vermagic = "781222125253ddb3b248afedb2143c4c";
    };
    kmodsIndexSha256 = "cef58a41c0422be5b87cdd3a9c94eadbbab00db8ca8bf5abf30a24629306e763";
    coreIndexSha256 = "dd67f452a63d3f2f089992156214de7a6735f4edff708a5568d303f4077b8af6";
    # Default-Packages of malta/le from the ImageBuilder's .targetinfo.
    defaultPackages = [
      "base-files" "ca-bundle" "dropbear" "fstools" "libc" "libgcc"
      "libustream-mbedtls" "logd" "mtd" "netifd" "uci" "uclient-fetch"
      "urandom-seed" "urngd" "procd-ujail" "dnsmasq" "firewall4" "nftables"
      "kmod-nft-offload" "odhcp6c" "odhcpd-ipv6only" "ppp" "ppp-mod-pppoe"
      "wpad-basic-mbedtls" "kmod-mac80211-hwsim" "kmod-pcnet32" "mkf2fs"
      "e2fsprogs"
    ];
  };

  sdk = {
    url = "${downloads}/ramips/mt76x8/openwrt-sdk-${version}-ramips-mt76x8_gcc-14.3.0_musl.Linux-x86_64.tar.zst";
    sha256 = "739cc7cdf28661e3e3a9c65a36ef40de2e66e2900e593c71888074ef6bf40eef";
  };

  dropbear = {
    version = "2025.89";
    # PKG_HASH from package/network/services/dropbear/Makefile.
    sha256 = "0d1f7ca711cfc336dc8a85e672cab9cfd8223a02fe2da0a4a7aeb58c9e113634";
  };
}
