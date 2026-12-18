# The router image and the QEMU image used by the VM tests.
#
# Both get the same configuration script, the same rebuilt dropbear and the
# same package removals. The QEMU image differs only where the hardware
# differs (board network layout) and adds a test SSH key and some test
# tooling.
{ pkgs, lib, openwrt, release, settings, routerConfig, dropbear }:

let
  removals = map (p: "-${p}");
  dropbearBinary = "${dropbear}/bin/dropbear";

  # Throwaway key that lets the VM tests log in. Only in the QEMU image.
  testKey = pkgs.runCommand "openwrt-test-ssh-key" { nativeBuildInputs = [ pkgs.openssh ]; } ''
    mkdir $out
    ssh-keygen -q -t ed25519 -N "" -C openwrt-vm-test -f $out/id_ed25519
  '';
in
{
  inherit testKey;

  router = openwrt.buildImage {
    inherit (release.router) target variant profile;
    packages = removals settings.removedPackages;
    files = routerConfig.files {
      board = "tl-mr6400-v5";
      inherit dropbearBinary;
    };
    postConfigure = routerConfig.fixPermissions;
  };

  qemu = openwrt.buildImage {
    inherit (release.malta) target variant;
    profile = "";
    extraImageName = "vmtest";
    packages =
      # procd-ujail is a malta default but is not on the router (its kernel
      # lacks namespaces); leave it out so services run the same way.
      removals (settings.removedPackages ++ [ "procd-ujail" ])
      # Test tooling: Wi-Fi client status, a bridge filter used by the LAN
      # client test, and the e1000 network driver (QEMU's emulated pcnet,
      # malta's default, loses short frames such as ARP between two VMs).
      ++ [ "hostapd-utils" "wpa-cli" "kmod-nft-bridge" "kmod-e1000" ];
    files = routerConfig.files {
      board = "qemu";
      inherit dropbearBinary;
      extraAuthorizedKeyFiles = [ "${testKey}/id_ed25519.pub" ];
    };
    postConfigure = routerConfig.fixPermissions;
    # The malta image recipe does not leave files where the upstream
    # builder's sanity check expects them; its postInstall check still
    # verifies that a root filesystem image was produced.
    postBuild = "";
  };
}
