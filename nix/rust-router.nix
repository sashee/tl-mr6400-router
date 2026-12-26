# Rust programs for the router (mipsel_24kc, soft-float, musl), built with nixpkgs' Rust.
#
# The router's CPU is a Rust target without a prebuilt standard library, so the standard
# library is compiled along with the program (cargo's build-std). That needs the library's
# source and the crates it depends on, both taken from nixpkgs' rustc source tarball, and
# nightly cargo flags, which RUSTC_BOOTSTRAP allows on the stable compiler. The linker and C
# library are the router's: OpenWrt's toolchain layer.
#
# Optimized for flash size, position-independent (OpenWrt builds its programs PIE too), and
# with panic=abort, but keeping panic and error messages and their source locations.
{ pkgs, lib, toolchain }:

let
  inherit (pkgs) rustc cargo;
  target = "mipsel-unknown-linux-musl";

  # The standard library's source and, out of the 1900 crates vendored in the rustc source,
  # the ones its Cargo.lock names.
  rustStd = pkgs.runCommand "rust-std-src-${rustc.version}"
    { nativeBuildInputs = [ pkgs.python3 ]; } ''
    top=rustc-${rustc.version}-src
    tar xzf ${rustc.src} $top/library
    crates=$(python3 -c '
    import sys, tomllib
    lock = tomllib.load(open(sys.argv[1], "rb"))
    for p in lock["package"]:
        if p.get("source", "").startswith("registry+"):
            print(f"{sys.argv[2]}/vendor/{p["name"]}-{p["version"]}")
    ' $top/library/Cargo.lock $top)
    tar xzf ${rustc.src} $crates
    mkdir $out
    mv $top/library $top/vendor $out/
  '';

  # The compiler's own sysroot plus the library source where cargo looks for it
  # (lib/rustlib/src/rust/library).
  sysroot = pkgs.runCommand "rust-sysroot-${rustc.version}" { } ''
    real=$(${rustc}/bin/rustc --print sysroot)
    mkdir -p $out/lib/rustlib/src/rust
    ln -s $real/lib/rustlib/* $out/lib/rustlib/
    ln -s ${rustStd}/library $out/lib/rustlib/src/rust/library
  '';
  rustcWithStdSource = pkgs.writeShellScript "rustc" ''
    exec ${rustc}/bin/rustc --sysroot ${sysroot} "$@"
  '';
  # The crates of the crate in `src` and of the standard library, in one directory source
  # (cargo replaces crates.io with a single one).
  vendor = pname: src: pkgs.runCommand "${pname}-vendor" { } ''
    mkdir $out
    for crate in ${pkgs.rustPlatform.importCargoLock { lockFile = "${src}/Cargo.lock"; }}/* ${rustStd}/vendor/*; do
      [ -e "$out/''${crate##*/}" ] || ln -s "$crate" $out/
    done
  '';

  # Shell setup for cargo builds for the router.
  setup = pname: src: ''
    tc=$(echo $STAGING_DIR/toolchain-*)
    # For build scripts that compile C for the router.
    export CC_mipsel_unknown_linux_musl=$tc/bin/mipsel-openwrt-linux-musl-gcc
    export AR_mipsel_unknown_linux_musl=$tc/bin/mipsel-openwrt-linux-musl-ar
    export CARGO_HOME=$TMPDIR/cargo
    mkdir -p $CARGO_HOME
    cat > $CARGO_HOME/config.toml <<EOF
    [source.crates-io]
    replace-with = "vendored"
    [source.vendored]
    directory = "${vendor pname src}"
    [target.${target}]
    linker = "$tc/bin/mipsel-openwrt-linux-musl-gcc"
    EOF
  '';

  commonEnv = {
    RUSTC = rustcWithStdSource;
    RUSTC_BOOTSTRAP = "1";
    STAGING_DIR = "${toolchain}/staging_dir";
  };
in
{
  inherit target;

  # The unit tests of the crate in `src`, compiled for the router and run on its CPU
  # (qemu-user with the toolchain's C library): what only shows on a 32-bit little-endian
  # MIPS with musl, such as a time_t of 32 bits, is caught here.
  test = { pname, src, env ? { } }: pkgs.stdenv.mkDerivation {
    pname = "${pname}-tests-${target}";
    version = "0";
    inherit src;
    nativeBuildInputs = [ cargo pkgs.qemu-user pkgs.jq ];
    dontConfigure = true;
    dontFixup = true;
    env = commonEnv // env;
    buildPhase = ''
      runHook preBuild
      ${setup pname src}
      tests=$(cargo test --frozen --target ${target} --no-run --message-format=json \
          -Zbuild-std=std,panic_unwind,test \
        | jq -r 'select(.profile.test == true) | .executable')
      for test in $tests; do
        qemu-mipsel -L $tc $test
      done
      runHook postBuild
    '';
    installPhase = "touch $out";
  };

  # The program `bin` of the crate in `src` (with its Cargo.lock), for the router. `env`
  # is added to the build environment.
  build = { pname, version, src, bin, env ? { } }:
    pkgs.stdenv.mkDerivation {
      pname = "${pname}-${target}";
      inherit version src;
      nativeBuildInputs = [ cargo ];
      dontConfigure = true;
      dontFixup = true;

      env = commonEnv // {
        CARGO_PROFILE_RELEASE_OPT_LEVEL = "z";
        CARGO_PROFILE_RELEASE_LTO = "fat";
        CARGO_PROFILE_RELEASE_CODEGEN_UNITS = "1";
        CARGO_PROFILE_RELEASE_PANIC = "abort";
      } // env;

      buildPhase = ''
        runHook preBuild
        ${setup pname src}
        # optimize_for_size replaces the default std features, which also drops backtrace
        # support (unused with panic=abort).
        cargo build --release --frozen --target ${target} --bin ${bin} \
          -Zbuild-std=std,panic_abort -Zbuild-std-features=optimize_for_size
        runHook postBuild
      '';

      # Stripped like OpenWrt strips the programs of its packages on this target
      # (CONFIG_USE_SSTRIP, CONFIG_SSTRIP_DISCARD_TRAILING_ZEROES).
      installPhase = ''
        runHook preInstall
        install -Dm0755 target/${target}/release/${bin} $out/bin/${bin}
        $STAGING_DIR/host/bin/sstrip -z $out/bin/${bin}
        runHook postInstall
      '';
    };
}
