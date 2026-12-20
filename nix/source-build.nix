# OpenWrt built from source, for the router and for the QEMU machine of the
# VM tests (nix/images.nix).
#
# Layers, so that a change rebuilds only what depends on it:
#
#   toolchain  host tools and cross toolchain (the bulk of the build time).
#              Depends only on the OpenWrt source and the CPU, not on
#              packages or settings. The router and the QEMU machine share
#              it: both are mipsel_24kc.
#   platform   per machine: kernel, packages and an ImageBuilder that
#              contains all of them, on top of the toolchain layer. Depends on
#              the package selection and build options (dropbear's).
#   image      a platform's ImageBuilder with a package selection and a files
#              overlay (mkImage).
#
# Each layer that compiles has its own fixed-output derivation with the source
# tarballs it needs (`make download`), the only steps with network access.
#
# OpenWrt's build expects a conventional Linux system (/usr/bin/env,
# /bin/bash) and so do many of the sources it unpacks. It runs in bubblewrap
# with a minimal such tree mounted over /usr and /bin of the Nix sandbox.
{ pkgs, lib, release }:

let
  # OpenWrt 25.12 predates GCC 16, nixpkgs' default host compiler.
  stdenv = pkgs.gcc14Stdenv;

  # OpenWrt leaves these out of dropbear on small-flash targets such as the
  # router; the spec requires Ed25519 keys and post-quantum key exchange.
  dropbearOptions = [
    "DROPBEAR_ED25519"
    "DROPBEAR_MLKEM768"
    "DROPBEAR_SNTRUP761"
  ];

  src = pkgs.fetchFromGitHub {
    owner = "openwrt";
    repo = "openwrt";
    rev = release.openwrtCommit;
    inherit (release.source) hash;
  };

  # .config seeds, completed by `make defconfig`.
  # A machine from nix/release.nix: target, subtarget and, if it has
  # devices, the device.
  targetConfig = { target, variant, profile ? null, ... }: [
    "CONFIG_TARGET_${target}=y"
    "CONFIG_TARGET_${target}_${variant}=y"
  ] ++ lib.optional (profile != null) "CONFIG_TARGET_${target}_${variant}_DEVICE_${profile}=y";
  # The default packages with dropbear's options, plus an ImageBuilder
  # that carries all built packages (CONFIG_IB_STANDALONE, the default). The
  # images remove the packages they do not want.
  platformOptions = map (o: "CONFIG_${o}=y") dropbearOptions ++ [ "CONFIG_IB=y" ];

  fhs = pkgs.runCommand "openwrt-build-fhs" { } ''
    mkdir -p $out/bin $out/usr/bin
    ln -s ${pkgs.bash}/bin/bash $out/bin/bash
    ln -s ${pkgs.bash}/bin/bash $out/bin/sh
    ln -s ${pkgs.bash}/bin/bash $out/usr/bin/bash
    ln -s ${pkgs.coreutils}/bin/env $out/usr/bin/env
    ln -s ${pkgs.perl}/bin/perl $out/usr/bin/perl
    ln -s ${pkgs.python3}/bin/python3 $out/usr/bin/python3
    ln -s ${pkgs.file}/bin/file $out/usr/bin/file
  '';

  # Make targets that build the host tools and the toolchain together with
  # the stamps OpenWrt checks to decide whether they are up to date. The
  # top-level Makefile includes tests/Makefile if it exists.
  layerTargets = pkgs.writeText "openwrt-layer-targets.mk" ''
    host-tools: $(tools/stamp-compile)
    cross-toolchain: $(toolchain/stamp-compile)
  '';

  # `fhs CMD` runs CMD in the conventional tree, without the Nix toolchain
  # variables, which would leak into the cross builds.
  shell = ''
    umask 022
    # OpenWrt assembles the root filesystem under its fakeroot, which also
    # tries the real chown and only ignores EPERM. The Nix sandbox answers
    # EINVAL (uid 0 is not mapped), which apk reports as an error for every
    # package; this makes fakeroot skip the real chown.
    export FAKEROOTDONTTRYCHOWN=1
    fhs() {
      env -u CC -u CXX -u CPP -u AR -u AS -u LD -u NM -u OBJCOPY -u OBJDUMP \
          -u RANLIB -u READELF -u SIZE -u STRINGS -u STRIP \
        bwrap --dev-bind / / --ro-bind ${fhs}/usr /usr --ro-bind ${fhs}/bin /bin -- "$@"
    }
  '';

  configure = config: ''
    ${shell}
    cp ${pkgs.writeText "openwrt-config-seed" (lib.concatLines config)} .config
    chmod u+w .config
    mkdir -p tests
    cp ${layerTargets} tests/Makefile
    fhs make defconfig
  '';

  # `stage NAME TARGETS...` runs make, timed. On failure, the failing step
  # is re-run single-threaded and verbose to show the error.
  stage = ''
    stage() {
      local name=$1; shift
      local start=$SECONDS
      echo "=== $name: make $*"
      fhs make -j"$NIX_BUILD_CORES" "$@" || {
        echo "=== $name failed; re-running single-threaded"
        fhs make -j1 V=s "$@" 2>&1 | tail -n 300
        exit 1
      }
      printf '%-10s %6d s\n' "$name" $((SECONDS - start)) | tee -a timings.txt
    }
  '';

  common = {
    inherit src;
    version = release.version;
    nativeBuildInputs = with pkgs; [
      bubblewrap perl python3 git wget curl rsync unzip zstd which file getopt bc
    ];
    buildInputs = [ pkgs.ncurses pkgs.zlib ];
    hardeningDisable = [ "all" ];
    # Keep OpenWrt's own config.guess and config.sub.
    dontUpdateAutotoolsGnuConfigScripts = true;
    dontConfigure = true;
    dontFixup = true;
  };

  # The source tarballs `make <targets>` fetches, for the given configuration.
  downloads = { name, config, targets, hash }: stdenv.mkDerivation (common // {
    pname = "openwrt-${name}-sources";
    nativeBuildInputs = common.nativeBuildInputs ++ [ pkgs.cacert ];
    SSL_CERT_FILE = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
    GIT_SSL_CAINFO = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
    impureEnvVars = lib.fetchers.proxyImpureEnvVars;
    outputHashMode = "recursive";
    outputHashAlgo = "sha256";
    outputHash = hash;

    buildPhase = ''
      runHook preBuild
      ${configure config}
      # What `make download` builds first.
      fhs make tools/flock/compile tools/zstd/compile
      fhs make -j8 ${targets}
      runHook postBuild
    '';
    installPhase = ''
      runHook preInstall
      # Leftovers of interrupted downloads would make the output hash vary.
      find dl -name '*.dl' -delete
      mv dl $out
      runHook postInstall
    '';
  });

  # Built from the router's configuration; nothing it builds depends on the
  # device.
  toolchainConfig = targetConfig release.router;

  toolchainSources = downloads {
    name = "toolchain";
    config = toolchainConfig;
    hash = release.source.downloadsHashes.toolchain;
    # erofs-utils needs the lz4 host tool, which tools/download skips because
    # the configuration does not enable it.
    targets = "tools/download toolchain/download tools/lz4/download";
  };

  toolchain = stdenv.mkDerivation (common // {
    pname = "openwrt-${release.router.target}-${release.router.variant}-toolchain";

    buildPhase = ''
      runHook preBuild
      ${configure toolchainConfig}
      cp -r ${toolchainSources} dl
      chmod -R u+w dl
      ${stage}
      stage tools host-tools
      stage toolchain cross-toolchain
      runHook postBuild
    '';
    installPhase = ''
      runHook preInstall
      mkdir $out
      mv staging_dir timings.txt $out/
      runHook postInstall
    '';
    passthru.sources = toolchainSources;
  });

  # Kernel, packages and an ImageBuilder with all of them for `machine`, on
  # top of the toolchain layer. `makeFlags` are added to every make run.
  mkPlatform = { name, machine, config, downloadsHash, makeFlags ? "", passthru ? { } }:
    let
      inherit (machine) target variant;
      sources = downloads {
        inherit name config;
        hash = downloadsHash;
        # package/download skips packages that are only build dependencies.
        targets = ''target/download package/download \
          $(python3 ${./source-build-host-deps.py} . | sed 's|.*|package/&/download|')'';
      };
    in
    stdenv.mkDerivation (common // {
      pname = "openwrt-${name}-platform";

      buildPhase = ''
        runHook preBuild
        # The toolchain layer, built in the same directory (/build/source).
        # OpenWrt rebuilds tools and toolchain unless their stamps are at
        # least as new as their sources (scripts/timestamp.pl). Here all of
        # them carry the store's timestamp, so the copy must keep it.
        cp -r --preserve=timestamps ${toolchain}/staging_dir .
        chmod -R u+w staging_dir
        ${configure config}
        cp -r ${sources} dl
        chmod -R u+w dl
        # The ImageBuilder tarball is unpacked right away (installPhase);
        # skip the slowest zstd level.
        substituteInPlace target/imagebuilder/Makefile \
          --replace-fail 'zstd -T0 --ultra -20' 'zstd -T0 -3'
        ${stage}
        # Takes seconds if the toolchain layer is reused.
        stage reuse host-tools cross-toolchain ${makeFlags}
        stage kernel target/compile ${makeFlags}
        stage packages package/compile ${makeFlags}
        stage images ${makeFlags}
        runHook postBuild
      '';
      installPhase = ''
        runHook preInstall
        mkdir ib
        tar --zstd -xf bin/targets/${target}/${variant}/*-imagebuilder-*.tar.zst -C ib
        mv ib/* $out
        mkdir $out/nix-build-info
        cp .config timings.txt $out/nix-build-info/
        runHook postInstall
      '';
      passthru = { inherit sources machine; } // passthru;
    });

  # Packages the VM tests need on the QEMU machine: Wi-Fi client status, a
  # bridge filter for the LAN client test, and the network card QEMU
  # emulates (its pcnet, malta's default, loses short frames such as ARP
  # between two VMs).
  qemuTestPackages = [ "hostapd-utils" "wpa-cli" "kmod-nft-bridge" "kmod-e1000" ];

  platforms = {
    router = mkPlatform {
      name = "router";
      machine = release.router;
      config = targetConfig release.router ++ platformOptions;
      downloadsHash = release.source.downloadsHashes.router;
    };

    # Built like the router, so that the VM tests run the router's userland
    # binaries (checked by the parity test, tests/parity).
    qemu = mkPlatform {
      name = "qemu";
      machine = release.qemu;
      config = targetConfig release.qemu ++ platformOptions
        ++ map (p: "CONFIG_PACKAGE_${p}=m") qemuTestPackages
        # The router's values for options whose defaults depend on the
        # target being small-flash, which malta is not.
        ++ [
          "CONFIG_PKG_ASLR_PIE_NONE=y"
          "# CONFIG_PKG_ASLR_PIE_REGULAR is not set"
          "# CONFIG_USE_FS_ACL_ATTR is not set"
          "# CONFIG_DROPBEAR_SFTPSERVER is not set"
          "# CONFIG_DROPBEAR_SK_KEYS is not set"
        ];
      # mac80211-hwsim, the simulated radios, selects 802.11ax and 802.11be
      # support, which changes how wpad is compiled (the only package that
      # reads these options); compile it as for the router.
      makeFlags = "CONFIG_DRIVER_11AX_SUPPORT= CONFIG_DRIVER_11BE_SUPPORT=";
      downloadsHash = release.source.downloadsHashes.qemu;
      passthru.testPackages = qemuTestPackages;
    };
  };

  # The platform's ImageBuilder run with `packages` (extra ones, and "-name"
  # to remove one) and the files overlay `files`.
  mkImage = { name, platform, packages, files }:
    let
      inherit (platform.machine) target variant;
      profile = platform.machine.profile or null;
    in
    stdenv.mkDerivation (common // {
      pname = "openwrt-${name}";
      src = platform;

      buildPhase = ''
        runHook preBuild
        ${shell}
        chmod -R u+w .
        # The packages come from packages/ (--repository); the file listing
        # remote ones is passed to apk too, but a standalone ImageBuilder
        # has none.
        touch repositories
        cp -r ${files} files
        chmod -R u+w files
        start=$SECONDS
        fhs make image ${lib.optionalString (profile != null) "PROFILE=${profile} "}FILES=files \
          PACKAGES=${lib.escapeShellArg (lib.concatStringsSep " " packages)}
        echo "image $((SECONDS - start)) s"
        runHook postBuild
      '';
      installPhase = ''
        runHook preInstall
        mkdir $out
        find bin/targets/${target}/${variant} -maxdepth 1 -type f -exec cp {} $out/ \;
        runHook postInstall
      '';
      # The tests check the build configuration (nix-build-info/.config).
      passthru = { inherit platform; };
    });
in
{
  inherit dropbearOptions toolchain platforms mkImage;
}
