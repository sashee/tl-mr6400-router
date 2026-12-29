# Test derivations, run by `nix flake check`.
#
#   image     static checks of the router image (size, packages, files)
#   firstboot the router image's first boot and a settings-keeping upgrade,
#             emulated with proot + qemu-user on its real root filesystem
#   vm        the QEMU (malta) image booted in QEMU: SSH, mcp-register through
#             ssh-mcp and in the shell history of an interactive login (a
#             terminal), service sandboxes, firewall, LAN client (DHCP, DNS,
#             IPv6, NAT), Wi-Fi (WPA2/WPA3) and upgrade
#   parity    the router and the QEMU image contain the same userland
#             binaries and kernel modules, and their kernels the same
#             sandbox and flash features, so the vm and flash checks test
#             what gets deployed
#   flash     the router image's root filesystem booted from a simulated
#             copy of the router's flash: after a TFTP install, across a
#             reboot, and through real sysupgrades that keep the settings, as
#             `nix run .#deploy` runs it and as the control program's upgrade
#             runs it against the impersonated internet
#   control   the control program's unit tests, on the build machine and on
#             the router's CPU (emulated)
#   timesync  the QEMU image's control program against the impersonated
#             internet (its real, built-in DoH and NTS providers and upgrade
#             source, tests/internet), in a network namespace
{ pkgs, lib, uci, settings, routerConfig, release, hardware, images, dropbearOptions, apps, mcpLaptop, revision, routerControl }:

let
  # Everything the tests compare against, derived from the same Nix values
  # that produce the images.
  expectations = {
    inherit (settings) hostname timezone wifi lte;
    authorizedKeys = settings.ssh.authorizedKeys;
    sshPort = settings.ssh.port;
    inherit (routerConfig) scriptPath historySeedPath;
    inherit (settings.mcpRegister) historyCommand;
    firewall = uci.normalizeSections routerConfig.firewall;
    ntp = builtins.head (uci.normalizeSections [ routerConfig.ntp ]);
    dropbear = uci.normalizeSections routerConfig.dropbear;
    boards = lib.mapAttrs (_: board: {
      wan = uci.normalizeOptions board.wan;
      leds = uci.normalizeSections board.leds;
    }) routerConfig.boards;
    inherit (settings) forbiddenPackages;
    requiredPackages = [
      "dropbear"
      "dnsmasq"
      "firewall4"
      "odhcpd-ipv6only"
      "hostapd-basic-mbedtls"
      "kmod-mt7603"
      "swconfig"
      "uqmi"
      "kmod-usb-net-qmi-wwan"
      "procd-ujail"
    ];
    postQuantumKex = [ "mlkem768x25519-sha256" "sntrup761x25519-sha512" ];
    inherit dropbearOptions;
    inherit (release.router) maxImageBytes;
    # What /etc/build-info holds.
    inherit revision;
    # The control program's providers, upgrade source and earliest believable time.
    inherit (settings) timeSync upgrade;
    inherit (routerControl) floor;
    # What the real router showed (nix/hardware.nix).
    inherit hardware;
  };

  configFile = name: config:
    pkgs.writeText "${name}.json" (builtins.toJSON ({ inherit expectations; } // config));

  python = pkgs.python3;

  # The impersonated internet of the timesync and flash tests (tests/internet):
  # the host the impersonated repository redirects release files to (the real
  # one is whatever the repository's host answers), the certificates, and what
  # runs it.
  githubFilesHost = "release-assets.githubusercontent.com";
  internetPki = pkgs.runCommand "internet-test-pki" { nativeBuildInputs = [ pkgs.openssl ]; } ''
    bash ${../tests/internet/pki.sh} $out \
      ${lib.escapeShellArg (toString (map (s: s.host) settings.timeSync.doh))} \
      ${lib.escapeShellArg (toString (map (s: s.host) settings.timeSync.nts))} \
      ${lib.escapeShellArg "${settings.upgrade.host} ${githubFilesHost}"}
  '';
  internet = {
    pki = internetPki;
    inherit githubFilesHost;
    python = "${pkgs.python3.withPackages (p: [ p.h2 ])}/bin/python3";
    dohServer = "${../tests}/internet/doh_server.py";
    githubServer = "${../tests}/internet/github_server.py";
    chronyd = "${pkgs.chrony}/bin/chronyd";
    chronyc = "${pkgs.chrony}/bin/chronyc";
    unshare = "${pkgs.util-linux}/bin/unshare";
    ip = "${pkgs.iproute2}/bin/ip";
  };

  runTest = name: { script, config, inputs ? [ ] }:
    let file = configFile name config; in
    pkgs.runCommand "openwrt-test-${name}"
      {
        nativeBuildInputs = [ python ] ++ inputs;
        # For running a test by hand: python3 tests/... $(nix build .#checks.x86_64-linux.<name>.config)
        passthru.config = file;
      } ''
      export HOME=$TMPDIR
      python3 -u ${script} ${file}
      touch $out
    '';
in
{
  # The control program's unit tests, on the build machine and on the router's CPU.
  control = pkgs.linkFarm "router-control-tests" {
    host = routerControl.unitTests;
    router = routerControl.routerTests;
  };

  image = runTest "image" {
    script = "${../tests}/image/image_check.py";
    config = {
      image = images.router;
      # The configuration the router image's packages were built with.
      buildConfig = "${images.router.platform}/nix-build-info/.config";
      kernelConfig = "${images.router.platform}/nix-build-info/kernel.config";
      kernelSymbols = "${images.router.platform}/nix-build-info/System.map";
      unsquashfs = "${pkgs.squashfsTools}/bin/unsquashfs";
      readelf = "${pkgs.binutils-unwrapped}/bin/readelf";
    };
  };

  firstboot = runTest "firstboot" {
    script = "${../tests}/firstboot/firstboot_test.py";
    config = {
      image = images.router;
      unsquashfs = "${pkgs.squashfsTools}/bin/unsquashfs";
      proot = "${pkgs.proot}/bin/proot";
      qemu = "${pkgs.qemu-user}/bin/qemu-mipsel";
    };
  };

  vm = runTest "vm" {
    script = "${../tests}/vm/router_test.py";
    inputs = [ pkgs.openssh ];
    config = {
      image = images.qemu;
      qemu = "${pkgs.qemu}/bin/qemu-system-mipsel";
      testKey = "${images.testKey}/id_ed25519";
      testPublicKey = "${images.testKey}/id_ed25519.pub";
      # The laptop-side commands, run against the VM.
      setWifiPassword = apps.set-wifi-password.program;
      mcpServer = "${mcpLaptop.hostToolsMcp}/bin/host-tools-mcp";
      mcpBroker = "${mcpLaptop.hostToolsMcp}/bin/host-tools-mcp-broker";
      sshMcp = "${mcpLaptop.sshMcp}/bin/ssh-mcp";
    };
  };

  timesync = runTest "timesync" {
    script = "${../tests}/timesync/timesync_test.py";
    inputs = [ pkgs.openssh ];
    config = internet // {
      image = images.qemu;
      qemu = "${pkgs.qemu}/bin/qemu-system-mipsel";
      testKey = "${images.testKey}/id_ed25519";
      nft = "${pkgs.nftables}/bin/nft";
      # The program built for the build machine, for the IPv6 tests.
      hostControl = "${routerControl.hostBinary}/bin/router-control";
    };
  };

  flash = runTest "flash" {
    script = "${../tests}/flash/flash_test.py";
    config = internet // {
      image = images.router;
      # The QEMU machine's kernel, built with the flash simulation, and its
      # network card driver, for the upgrade.
      qemuImage = images.qemu;
      qemu = "${pkgs.qemu}/bin/qemu-system-mipsel";
      unsquashfs = "${pkgs.squashfsTools}/bin/unsquashfs";
    };
  };

  parity = runTest "parity" {
    script = "${../tests}/parity/parity_check.py";
    config = {
      router = images.router;
      qemu = images.qemu;
      routerBuildConfig = "${images.router.platform}/nix-build-info/.config";
      qemuBuildConfig = "${images.qemu.platform}/nix-build-info/.config";
      routerKernelConfig = "${images.router.platform}/nix-build-info/kernel.config";
      qemuKernelConfig = "${images.qemu.platform}/nix-build-info/kernel.config";
      # Kernel module packages only the QEMU image may have: its test
      # tooling and the drivers of its emulated hardware (simulated radios,
      # malta's network card).
      qemuOnlyKmods = images.qemu.platform.testPackages ++ [ "kmod-mac80211-hwsim" "kmod-pcnet32" ];
      unsquashfs = "${pkgs.squashfsTools}/bin/unsquashfs";
    };
  };
}
