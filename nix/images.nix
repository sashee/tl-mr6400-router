# The router image and the image of the QEMU machine the VM tests boot.
#
# Both are built from source (nix/source-build.nix), with the same
# configuration script, package removals and mcp-register binary. The QEMU
# image differs where the hardware differs (board network layout) and adds a
# test SSH key and the test tooling.
{ pkgs, settings, routerConfig, sourceBuild, mcpRegister, routerControl, revision }:

let
  removals = map (p: "-${p}");
  inherit (sourceBuild) platforms;
  addedPackages = [
    # The Wi-Fi access point without wpa_supplicant (see removedPackages).
    "hostapd-basic-mbedtls"
    # Runs the services in the sandboxes OpenWrt defines for them (a default
    # package only where the kernel has namespaces by default, so not on the
    # router).
    "procd-ujail"
  ];

  # Throwaway key that lets the VM tests log in. Only in the QEMU image.
  testKey = pkgs.runCommand "openwrt-test-ssh-key" { nativeBuildInputs = [ pkgs.openssh ]; } ''
    mkdir $out
    ssh-keygen -q -t ed25519 -N "" -C openwrt-vm-test -f $out/id_ed25519
  '';

  # The commit of this repository the image is built from (flake.nix). Not a
  # configuration file of any package, so an upgrade replaces it rather than
  # keeping the old one.
  buildInfo = pkgs.writeText "build-info" "${revision}\n";

  # The files overlay: the configuration, mcp-register on the PATH, the control
  # program and its service, and the build's commit.
  files = args: pkgs.runCommand "openwrt-files-${args.board}" { } ''
    cp -r ${routerConfig.files args} $out
    chmod -R u+w $out
    install -Dm0755 ${mcpRegister}/bin/mcp-register $out/usr/bin/mcp-register
    cp -r ${routerControl.files}/. $out/
    chmod -R u+w $out
    install -Dm0644 ${buildInfo} $out/etc/build-info
  '';
in
{
  inherit testKey;

  router = sourceBuild.mkImage {
    name = "router";
    platform = platforms.router;
    packages = removals settings.removedPackages ++ addedPackages;
    files = files { board = "tl-mr6400-v5"; };
  };

  qemu = sourceBuild.mkImage {
    name = "qemu";
    platform = platforms.qemu;
    packages = removals settings.removedPackages ++ addedPackages
      ++ platforms.qemu.testPackages;
    files = files {
      board = "qemu";
      extraAuthorizedKeyFiles = [ "${testKey}/id_ed25519.pub" ];
    };
  };
}
