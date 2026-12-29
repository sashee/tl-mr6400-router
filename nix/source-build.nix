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
# The OpenWrt source is the flake input `openwrt`. Which source tarballs a
# layer needs, and their hashes, come from that source too: `make download`
# runs with a stand-in for the downloader that records the requests
# (downloadList, read while evaluating), and each tarball is fetched by
# itself with the hash OpenWrt records for it. Updating the input is all an
# OpenWrt update takes.
#
# OpenWrt's build expects a conventional Linux system (/usr/bin/env,
# /bin/bash) and so do many of the sources it unpacks. It runs in bubblewrap
# with a minimal such tree mounted over /usr and /bin.
{ pkgs, lib, release, openwrt }:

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

  src = "${openwrt}";

  # The version this source calls itself (VERSION_NUMBER's default in
  # include/version.mk, e.g. 25.12-SNAPSHOT on the release branch), and the
  # commit.
  version = lib.pipe "${openwrt}/include/version.mk" [
    builtins.readFile
    (lib.splitString "\n")
    (lib.findFirst (lib.hasPrefix "VERSION_NUMBER:=$(if ")
      (throw "no VERSION_NUMBER in include/version.mk"))
    (lib.removeSuffix ")")
    (lib.splitString ",")
    lib.last
    (number: "${number}-${openwrt.shortRev}")
  ];

  # OpenWrt's own mirrors carry every source tarball its builds need,
  # including the ones made from git checkouts.
  mirrors = [
    "https://sources.cdn.openwrt.org"
    "https://sources.openwrt.org"
    "https://mirror2.openwrt.org/sources"
  ];

  # .config seeds, completed by `make defconfig`.
  # A machine from nix/release.nix: target, subtarget and, if it has
  # devices, the device.
  targetConfig = { target, variant, profile ? null, ... }: [
    "CONFIG_TARGET_${target}=y"
    "CONFIG_TARGET_${target}_${variant}=y"
  ] ++ lib.optional (profile != null) "CONFIG_TARGET_${target}_${variant}_DEVICE_${profile}=y";
  # The sandboxes OpenWrt defines for services (procd jails, run by ujail)
  # and the kernel features they use: mount, PID, IPC and UTS namespaces.
  # Small-flash targets like the router have namespaces off by default. User
  # and network namespaces stay off: no sandbox needs them, and they enlarge
  # the kernel's attack surface.
  sandboxOptions = [
    "CONFIG_PACKAGE_procd-ujail=y"
    "CONFIG_KERNEL_NAMESPACES=y"
    "CONFIG_KERNEL_UTS_NS=y"
    "CONFIG_KERNEL_IPC_NS=y"
    "CONFIG_KERNEL_PID_NS=y"
    "# CONFIG_KERNEL_USER_NS is not set"
    "# CONFIG_KERNEL_NET_NS is not set"
  ];

  # The default packages with dropbear's options and the sandboxes, the
  # Wi-Fi access point without wpa_supplicant, plus an ImageBuilder that
  # carries all built packages (CONFIG_IB_STANDALONE, the default). The images
  # remove the packages they do not want.
  #
  # No initramfs kernel (a second kernel with the root filesystem built in,
  # which nothing here uses): the kernel's configuration and symbols in
  # nix-build-info are then the flash kernel's.
  platformOptions = map (o: "CONFIG_${o}=y") dropbearOptions ++ sandboxOptions
    ++ [ "CONFIG_PACKAGE_hostapd-basic-mbedtls=m" "CONFIG_IB=y" "# CONFIG_TARGET_ROOTFS_INITRAMFS is not set" ];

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
  # variables, which would leak into the cross builds. The tree is a new root
  # with the sandbox's top-level directories plus /bin and /usr: mounting
  # over the sandbox root instead needs a /usr there to mount on, which the
  # build user cannot create where the sandbox has none.
  shell = ''
    umask 022
    # OpenWrt assembles the root filesystem under its fakeroot, which also
    # tries the real chown and only ignores EPERM. The Nix sandbox answers
    # EINVAL (uid 0 is not mapped), which apk reports as an error for every
    # package; this makes fakeroot skip the real chown.
    export FAKEROOTDONTTRYCHOWN=1
    fhs() {
      local binds=() entry
      for entry in /*; do
        case "$entry" in
          /bin | /usr) ;;
          *) if [ -L "$entry" ]; then
               binds+=(--symlink "$(readlink "$entry")" "$entry")
             else
               binds+=(--dev-bind "$entry" "$entry")
             fi ;;
        esac
      done
      env -u CC -u CXX -u CPP -u AR -u AS -u LD -u NM -u OBJCOPY -u OBJDUMP \
          -u RANLIB -u READELF -u SIZE -u STRINGS -u STRIP \
        bwrap "''${binds[@]}" --ro-bind ${fhs}/usr /usr --ro-bind ${fhs}/bin /bin -- "$@"
    }
  '';

  configure = config: ''
    ${shell}
    # The revision and date OpenWrt stamps into the build (scripts/getver.sh,
    # scripts/get_source_date_epoch.sh); without git metadata it would use
    # "unknown" and the time of the build.
    echo ${openwrt.shortRev} > version
    echo ${toString openwrt.lastModified} > version.date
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
    inherit src version;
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

  # What `make <targets>` downloads for `config`, as JSON:
  # [{ file, hash, urlFile, urls }]. `make download` runs with a stand-in for
  # OpenWrt's downloader that only records the requests, so no network is
  # needed.
  downloadList = { name, config, targets }: stdenv.mkDerivation (common // {
    pname = "openwrt-${name}-download-list";
    nativeBuildInputs = common.nativeBuildInputs ++ [ pkgs.jq ];

    buildPhase = ''
      runHook preBuild
      ${configure config}
      # What `make download` builds first and recording needs (its zstd is
      # only for packing git checkouts).
      fhs make tools/flock/compile
      cp ${./source-build-record-download.py} scripts/download.pl
      export OPENWRT_DOWNLOAD_LIST=$PWD/downloads.jsonl
      touch "$OPENWRT_DOWNLOAD_LIST"
      # The empty files the stand-in leaves fail the hash checks after some
      # downloads; -k goes on with the others.
      fhs make -k -j8 ${targets} || true
      runHook postBuild
    '';
    installPhase = ''
      runHook preInstall
      jq --slurp '
        group_by(.file)
        | map(if (map(.hash) | unique | length) > 1
              then error("conflicting hashes for \(.[0].file)") else .[0] end)
      ' "$OPENWRT_DOWNLOAD_LIST" > $out
      [ "$(jq length $out)" -gt 0 ] || { echo "no downloads recorded" >&2; exit 1; }
      runHook postInstall
    '';
  });

  # One source tarball, from OpenWrt's mirrors or else upstream, checked
  # against the hash OpenWrt records for it.
  fetchSource = { file, hash, urlFile, urls }:
    assert lib.assertMsg (builtins.match "[0-9a-f]{64}" hash != null)
      "OpenWrt records no SHA-256 for ${file} (${hash})";
    pkgs.fetchurl {
      name = lib.strings.sanitizeDerivationName file;
      urls = map (mirror: "${mirror}/${file}") mirrors
        ++ map (url: "${url}/${urlFile}") (lib.filter (lib.hasPrefix "http") urls);
      sha256 = hash;
    };

  # The source tarballs `make <targets>` needs for `config`, as a directory
  # for dl/. Reads downloadList while evaluating (import from derivation).
  downloads = args@{ name, ... }:
    pkgs.linkFarm "openwrt-${name}-sources" (map
      (download: { name = download.file; path = fetchSource download; })
      (lib.importJSON (downloadList args)));

  # Built from the router's configuration; nothing it builds depends on the
  # device.
  toolchainConfig = targetConfig release.router;

  toolchainSources = downloads {
    name = "toolchain";
    config = toolchainConfig;
    # erofs-utils needs the lz4 host tool, which tools/download skips because
    # the configuration does not enable it.
    targets = "tools/download toolchain/download tools/lz4/download";
  };

  toolchain = stdenv.mkDerivation (common // {
    pname = "openwrt-${release.router.target}-${release.router.variant}-toolchain";

    buildPhase = ''
      runHook preBuild
      ${configure toolchainConfig}
      cp -rL ${toolchainSources} dl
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
  # top of the toolchain layer. `kernelConfig` lines are added to the
  # target's kernel configuration (target/linux/<target>/config-<version>,
  # which overrides the generic one), `kernelPatches` to the target's kernel
  # patches. `packagePatches` maps a package's directory (under package/) to
  # a directory of patches that are added to its own; one that no longer
  # applies, for example because OpenWrt has it now, fails the build.
  # `makeFlags` are added to every make run.
  mkPlatform = { name, machine, config, kernelConfig ? [ ], kernelPatches ? [ ], packagePatches ? { }, makeFlags ? "", passthru ? { } }:
    let
      inherit (machine) target variant;
      kernelConfigFile = pkgs.writeText "openwrt-${name}-kernel-config" (lib.concatLines kernelConfig);
      sources = downloads {
        inherit name config;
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
        ${lib.optionalString (kernelConfig != [ ]) ''
          for file in target/linux/${target}/config-[0-9]*; do
            cat ${kernelConfigFile} >> "$file"
          done
        ''}
        ${lib.concatMapStrings (patch: ''
          for file in target/linux/${target}/config-[0-9]*; do
            mkdir -p "target/linux/${target}/patches-''${file##*/config-}"
            cp ${patch} "target/linux/${target}/patches-''${file##*/config-}/${baseNameOf patch}"
          done
        '') kernelPatches}${lib.concatStrings (lib.mapAttrsToList (package: patches: ''
          mkdir -p package/${package}/patches
          cp ${patches}/*.patch package/${package}/patches/
        '') packagePatches)}
        cp -rL ${sources} dl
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
        cp build_dir/target-*/linux-*_*/linux-[0-9]*/.config $out/nix-build-info/kernel.config
        # The kernel's symbol addresses: where it expects the appended
        # device tree, its entry point and its end (tests/image).
        cp build_dir/target-*/linux-*_*/linux-[0-9]*/System.map $out/nix-build-info/System.map
        runHook postInstall
      '';
      passthru = { inherit sources machine; } // passthru;
    });

  # Packages the VM tests need on the QEMU machine: the Wi-Fi client (which
  # the router does not have) and its status, a bridge filter for the LAN
  # client test, and the network card QEMU emulates (its pcnet, malta's
  # default, loses short frames such as ARP between two VMs).
  qemuTestPackages = [
    "wpa-supplicant-mbedtls"
    "hostapd-utils"
    "wpa-cli"
    "kmod-nft-bridge"
    "kmod-e1000"
  ];

  platforms = {
    router = mkPlatform {
      name = "router";
      machine = release.router;
      config = targetConfig release.router ++ platformOptions;
      # Fixes of the router's Wi-Fi driver (mt7603e) from upstream mt76,
      # which are in OpenWrt's main branch but not in 25.12: how it handles
      # frames, among them BlockAck requests, for a client that enters or
      # leaves power save. To try against internet stalls of 8 to 48 s, in
      # which a client acknowledges the frames of one Wi-Fi priority (TID)
      # but does not process them. Remove them when OpenWrt's mt76 is from
      # 2026-12-14 or later.
      packagePatches."kernel/mt76" = ./mt76-patches;
    };

    # Built like the router, so that the VM tests run the router's userland
    # binaries (checked by the parity test, tests/parity).
    qemu = mkPlatform {
      name = "qemu";
      machine = release.qemu;
      config = targetConfig release.qemu ++ platformOptions
        ++ map (p: "CONFIG_PACKAGE_${p}=m") qemuTestPackages
        # The router's values for options whose defaults depend on the
        # target being small-flash, which malta is not: of packages, and of
        # the kernel (config/Config-kernel.in; the parity check compares
        # all of OpenWrt's kernel options).
        ++ [
          "CONFIG_PKG_ASLR_PIE_NONE=y"
          "# CONFIG_PKG_ASLR_PIE_REGULAR is not set"
          "# CONFIG_USE_FS_ACL_ATTR is not set"
          "# CONFIG_DROPBEAR_SFTPSERVER is not set"
          "# CONFIG_DROPBEAR_SK_KEYS is not set"
          "# CONFIG_DROPBEAR_ECDSA is not set"
          "# CONFIG_KERNEL_AIO is not set"
          "# CONFIG_KERNEL_CGROUPS is not set"
          "CONFIG_KERNEL_CC_OPTIMIZE_FOR_SIZE=y"
          "# CONFIG_KERNEL_CC_OPTIMIZE_FOR_PERFORMANCE is not set"
          "# CONFIG_KERNEL_DEBUG_INFO is not set"
          "# CONFIG_KERNEL_ELF_CORE is not set"
          "# CONFIG_KERNEL_EROFS_FS_SECURITY is not set"
          "# CONFIG_KERNEL_EROFS_FS_XATTR is not set"
          "# CONFIG_KERNEL_EXT4_FS_SECURITY is not set"
          "# CONFIG_KERNEL_F2FS_FS_SECURITY is not set"
          "# CONFIG_KERNEL_FANOTIFY is not set"
          "# CONFIG_KERNEL_FHANDLE is not set"
          "# CONFIG_KERNEL_IPV6_SEG6_LWTUNNEL is not set"
          "# CONFIG_KERNEL_JFFS2_FS_SECURITY is not set"
          "# CONFIG_KERNEL_KALLSYMS is not set"
          "# CONFIG_KERNEL_KEYS is not set"
          "# CONFIG_KERNEL_MPTCP is not set"
          "# CONFIG_KERNEL_NET_L3_MASTER_DEV is not set"
          "# CONFIG_KERNEL_NF_CONNTRACK_TIMEOUT is not set"
          "# CONFIG_KERNEL_POSIX_MQUEUE is not set"
          "CONFIG_KERNEL_PROC_STRIPPED=y"
          "CONFIG_KERNEL_SQUASHFS_FRAGMENT_CACHE_SIZE=2"
          "# CONFIG_KERNEL_SWAP is not set"
          "# CONFIG_KERNEL_UBIFS_FS_SECURITY is not set"
        ];
      # The flash test (tests/flash) boots the router's root filesystem
      # from a disk that stands in for the router's flash chip: block2mtd
      # turns the disk into a flash device at boot, the kernel command line
      # partitions it like the router's device tree does, and the kernel
      # splits the firmware partition with the router's TP-Link parser.
      kernelConfig = [
        "CONFIG_MTD_BLOCK2MTD=y"
        "CONFIG_MTD_CMDLINE_PARTS=y"
        "CONFIG_MTD_SPLIT_FIRMWARE=y"
        "CONFIG_MTD_SPLIT_TPLINK_FW=y"
        # The router's squashfs decompressor (ramips' kernel configuration),
        # so that the root filesystem is read the way the router reads it.
        "CONFIG_SQUASHFS_COMPILE_DECOMP_SINGLE=y"
        "# CONFIG_SQUASHFS_COMPILE_DECOMP_MULTI_PERCPU is not set"
      ];
      # block2mtd's reads must not wait inside the bio submission of the
      # flash device's block driver (mtdblock), where the root filesystem
      # is read: see the patch.
      kernelPatches = [ ./qemu-kernel-patches/990-block2mtd-read-outside-bio-submission.patch ];
      # mac80211-hwsim, the simulated radios, selects 802.11ax and 802.11be
      # support, which changes how hostapd is compiled (the only package that
      # reads these options); compile it as for the router.
      makeFlags = "CONFIG_DRIVER_11AX_SUPPORT= CONFIG_DRIVER_11BE_SUPPORT=";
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
