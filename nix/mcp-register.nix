# mcp-register (github.com/sashee/dotfiles) for the router, and the
# laptop-side programs the VM test drives it with, all from the flake input
# `dotfiles`.
#
# The router's CPU (mipsel, soft-float, musl) is a Rust target without a
# prebuilt standard library, so the standard library is compiled along with
# the program (cargo's build-std). That needs the library's source and the
# crates it depends on, both taken from nixpkgs' rustc source tarball, and
# nightly cargo flags, which RUSTC_BOOTSTRAP allows on the stable compiler.
# The linker and C library are the router's: OpenWrt's toolchain layer.
{ pkgs, lib, dotfiles, toolchain }:

let
  inherit (pkgs) rustc cargo;
  hostTools = "${dotfiles}/nix-utils/host-tools-mcp";
  crate = "${hostTools}/crate/mcp-register";
  target = "mipsel-unknown-linux-musl";

  # The standard library's source and, out of the 1900 crates vendored in the
  # rustc source, the ones its Cargo.lock names.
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

  # The compiler's own sysroot plus the library source where cargo looks for
  # it (lib/rustlib/src/rust/library).
  sysroot = pkgs.runCommand "rust-sysroot-${rustc.version}" { } ''
    real=$(${rustc}/bin/rustc --print sysroot)
    mkdir -p $out/lib/rustlib/src/rust
    ln -s $real/lib/rustlib/* $out/lib/rustlib/
    ln -s ${rustStd}/library $out/lib/rustlib/src/rust/library
  '';
  rustcWithStdSource = pkgs.writeShellScript "rustc" ''
    exec ${rustc}/bin/rustc --sysroot ${sysroot} "$@"
  '';

  # The crates of mcp-register and of the standard library, in one directory
  # source (cargo replaces crates.io with a single one).
  vendor = pkgs.runCommand "mcp-register-vendor" { } ''
    mkdir $out
    for crate in ${pkgs.rustPlatform.importCargoLock { lockFile = "${crate}/Cargo.lock"; }}/* ${rustStd}/vendor/*; do
      [ -e "$out/''${crate##*/}" ] || ln -s "$crate" $out/
    done
  '';

  binary = pkgs.stdenv.mkDerivation {
    pname = "mcp-register-${target}";
    version = dotfiles.shortRev or "dirty";
    src = crate;
    nativeBuildInputs = [ cargo ];
    dontConfigure = true;
    dontFixup = true;

    env = {
      RUSTC = rustcWithStdSource;
      RUSTC_BOOTSTRAP = "1";
      STAGING_DIR = "${toolchain}/staging_dir";
      # Optimized for flash size. Panic messages, error messages and their
      # source locations all stay.
      CARGO_PROFILE_RELEASE_OPT_LEVEL = "z";
      CARGO_PROFILE_RELEASE_LTO = "fat";
      CARGO_PROFILE_RELEASE_CODEGEN_UNITS = "1";
      CARGO_PROFILE_RELEASE_PANIC = "abort";
    };

    buildPhase = ''
      runHook preBuild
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
      directory = "${vendor}"
      [target.${target}]
      linker = "$tc/bin/mipsel-openwrt-linux-musl-gcc"
      EOF
      # optimize_for_size replaces the default std features, which also
      # drops backtrace support (unused with panic=abort).
      cargo build --release --frozen --target ${target} \
        -Zbuild-std=std,panic_abort -Zbuild-std-features=optimize_for_size
      runHook postBuild
    '';

    # Stripped like OpenWrt strips the programs of its packages on this
    # target (CONFIG_USE_SSTRIP, CONFIG_SSTRIP_DISCARD_TRAILING_ZEROES).
    installPhase = ''
      runHook preInstall
      install -Dm0755 target/${target}/release/mcp-register $out/bin/mcp-register
      $STAGING_DIR/host/bin/sstrip -z $out/bin/mcp-register
      runHook postInstall
    '';
  };
in
{
  inherit binary;

  # The laptop side, from the same dotfiles commit as the router's binary,
  # for the VM test: the MCP server and broker (host-tools-mcp, whose own
  # tests run in the dotfiles repository) and ssh-mcp, built the way
  # nix-utils/host-tools-mcp/default.nix builds it.
  laptop = {
    hostToolsMcp = (import hostTools { inherit pkgs; }).hostToolsMcp.overrideAttrs { doCheck = false; };
    sshMcp = pkgs.writeShellScriptBin "ssh-mcp" ''
      setup_script=${hostTools}/ssh-mcp-setup.sh
      ${builtins.readFile "${hostTools}/ssh-mcp.sh"}
    '';
  };
}
