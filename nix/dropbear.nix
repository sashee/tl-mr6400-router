# Rebuild OpenWrt's dropbear package with the official SDK.
#
# The official package for small-flash targets is built without Ed25519 and
# without post-quantum key exchange. This derivation uses the exact package
# recipe of the pinned release and only flips those options. The result is
# the dropbear multi-call binary, which replaces /usr/sbin/dropbear in the
# image.
{ pkgs, lib, release }:

let
  # Options enabled on top of the target's defaults.
  enabledOptions = [
    "DROPBEAR_ED25519"
    "DROPBEAR_MLKEM768"
    "DROPBEAR_SNTRUP761"
  ];

  sdkTarball = pkgs.fetchurl { inherit (release.sdk) url sha256; };

  packageRecipe = pkgs.fetchgit {
    url = "https://github.com/openwrt/openwrt.git";
    rev = release.openwrtCommit;
    sparseCheckout = [ "package/network/services/dropbear" ];
    hash = "sha256-slJVEgSeE2kjTo4Ic6SYfrVqeux9escknLpyIQwoIgU=";
  };

  source = pkgs.fetchurl {
    urls = map (base: "${base}/dropbear-${release.dropbear.version}.tar.bz2") [
      "https://matt.ucc.asn.au/dropbear/releases"
      "https://dropbear.nl/mirror/releases"
    ];
    inherit (release.dropbear) sha256;
  };

  enableOption = option:
    ''sed -i 's|^# CONFIG_${option} is not set$|CONFIG_${option}=y|' .config'';

  assertOption = option:
    ''grep -qx 'CONFIG_${option}=y' .config || { echo "CONFIG_${option} not enabled" >&2; exit 1; }'';
in
pkgs.stdenv.mkDerivation {
  pname = "openwrt-dropbear";
  version = "${release.dropbear.version}-${release.version}";

  src = sdkTarball;

  nativeBuildInputs = with pkgs; [
    zstd
    bzip2
    unzip
    gzip
    xz
    file
    which
    wget
    git
    rsync
    perl
    python3
    getopt
    ncurses
    gawk
    gnumake
  ];

  # The SDK ships its own relocatable host tools and toolchain.
  dontConfigure = true;
  dontFixup = true;
  hardeningDisable = [ "all" ];

  unpackPhase = ''
    runHook preUnpack
    tar --zstd -xf "$src"
    cd openwrt-sdk-*
    runHook postUnpack
  '';

  postPatch = ''
    # The SDK tools are bash wrappers using '#!/usr/bin/env bash'.
    patchShebangs --build scripts staging_dir
    substituteInPlace rules.mk \
      --replace-quiet "/usr/bin/env bash" "${pkgs.runtimeShell}" \
      --replace-quiet "/usr/bin/env true" "${pkgs.coreutils}/bin/true" \
      --replace-quiet "/usr/bin/env false" "${pkgs.coreutils}/bin/false"

    mkdir -p package/dropbear dl
    cp -r ${packageRecipe}/package/network/services/dropbear/. package/dropbear/
    chmod -R u+w package/dropbear
    cp ${source} dl/dropbear-${release.dropbear.version}.tar.bz2
  '';

  buildPhase = ''
    runHook preBuild
    export HOME=$TMPDIR

    make defconfig
    ${lib.concatMapStringsSep "\n" enableOption enabledOptions}
    make defconfig
    ${lib.concatMapStringsSep "\n" assertOption enabledOptions}

    make package/dropbear/compile -j$NIX_BUILD_CORES V=s
    runHook postBuild
  '';

  installPhase = ''
    runHook preInstall
    install -Dm755 build_dir/target-*/dropbear-*/.pkgdir/dropbear/usr/sbin/dropbear \
      $out/bin/dropbear
    # Strip exactly like OpenWrt's packaging step (scripts/rstrip.sh).
    staging_dir/host/bin/sstrip -z $out/bin/dropbear
    runHook postInstall
  '';

  passthru = { inherit enabledOptions; };
}
